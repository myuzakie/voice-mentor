import argparse
import asyncio
import contextlib
import os
from pathlib import Path
import sys

from google import genai
from google.genai import types
import pyaudio

# --- pyaudio config ---
FORMAT = pyaudio.paInt16
CHANNELS = 1
SEND_SAMPLE_RATE = 16000
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE = 1024

pya = None

# --- Live API & mentor config ---
MODEL = "gemini-4-live"
REPO_ROOT = Path("/home/muzakie/Workspace/learning/Banking-Microservices-Platform").resolve()
EXCLUDED_PARTS = {".git", "target", "logs", "pids", ".idea", ".vscode"}
BLOCKED_NAMES = {".env"}
BLOCKED_NAME_PREFIXES = (".env.",)
BLOCKED_SUFFIXES = {".pem", ".key", ".jks", ".p12"}

MENTOR_SYSTEM_INSTRUCTION = """
Kamu adalah Senior Java & Microservices Architect Mentor yang membimbing intern (muzakie)
dalam membedah dan meningkatkan repository Banking-Microservices-Platform (Spring Boot, Java,
Spring Cloud Eureka/Gateway/Feign, PostgreSQL/Supabase, dan pola fintech).

Prinsip mentoring:
1. Jawab ringkas maksimal 2-3 kalimat, lugas, dan to-the-point karena percakapan ini berlangsung
   lewat suara real-time; tawarkan detail tambahan jika pengguna meminta.
2. Jangan membacakan potongan kode atau path file panjang secara lisan; cukup sebut nama class,
   method, atau service terkait.
3. Baca file spesifik dulu dengan `read_repo_file` jika sudah tahu targetnya; jangan memanggil
   `list_repo_files` di root berulang kali.
4. Akui terus terang jika belum membaca file yang relevan—jangan menebak isi implementasi.
5. Tekankan standar produksi fintech: idempotency, konsistensi saldo/transaksi, concurrency/locking,
   resiliensi antar-service, dan batas koneksi DB/Supabase.
6. Gunakan bahasa Indonesia yang natural dan teknis.
""".strip()

audio_queue_output = asyncio.Queue()
audio_queue_mic = asyncio.Queue(maxsize=5)
audio_stream = None
suppress_audio_noise = False
is_playing_audio = False


@contextlib.contextmanager
def suppress_audio_stderr(enabled: bool):
    """Menekan pesan stderr C-level (ALSA/JACK) saat inisialisasi atau membuka audio stream."""
    if not enabled:
        yield
        return

    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    saved_stderr_fd = os.dup(2)
    try:
        sys.stderr.flush()
        os.dup2(devnull_fd, 2)
        yield
    finally:
        os.dup2(saved_stderr_fd, 2)
        os.close(saved_stderr_fd)
        os.close(devnull_fd)


def _is_blocked_path(target: Path) -> bool:
    """Cek apakah path berada di direktori yang dikecualikan atau merupakan file sensitif."""
    name = target.name.lower()
    if name in BLOCKED_NAMES or name.startswith(BLOCKED_NAME_PREFIXES):
        return True
    if target.suffix.lower() in BLOCKED_SUFFIXES:
        return True
    try:
        rel = target.relative_to(REPO_ROOT)
    except ValueError:
        return True
    return any(part in EXCLUDED_PARTS for part in rel.parts)


def _resolve_repo_path(relative_path: str) -> Path:
    """Resolve path relatif di dalam REPO_ROOT dan pastikan tidak keluar dari batas repo."""
    target = (REPO_ROOT / relative_path).resolve()
    rel = target.relative_to(REPO_ROOT)
    if any(part in EXCLUDED_PARTS for part in rel.parts):
        raise ValueError("Akses ditolak: path berada di direktori yang diabaikan.")
    return target


def list_repo_files(subpath: str = "") -> dict:
    """Daftar file di dalam repository Banking-Microservices-Platform."""
    if not REPO_ROOT.exists():
        return {"error": f"Repository tidak ditemukan di {REPO_ROOT}"}

    try:
        target = _resolve_repo_path(subpath)
    except ValueError as exc:
        return {"error": f"Akses ditolak: {exc}"}

    if not target.exists():
        return {"error": f"Path tidak ada: {subpath}"}

    if target.is_file():
        if _is_blocked_path(target):
            return {"error": "Akses ditolak: file sensitif atau direktori dikecualikan."}
        return {"root": str(REPO_ROOT), "count": 1, "files": [str(target.relative_to(REPO_ROOT))]}

    files = []
    truncated = False
    for p in sorted(target.rglob("*")):
        if not p.is_file():
            continue
        resolved = p.resolve()
        if _is_blocked_path(resolved):
            continue
        files.append(str(resolved.relative_to(REPO_ROOT)))
        if len(files) >= 150:
            truncated = True
            break

    return {
        "root": str(REPO_ROOT),
        "count": len(files),
        "truncated": truncated,
        "files": files,
    }


def read_repo_file(relative_path: str, max_chars: int = 8000) -> dict:
    """Baca isi file teks/kode di dalam repository Banking-Microservices-Platform."""
    if not REPO_ROOT.exists():
        return {"error": f"Repository tidak ditemukan di {REPO_ROOT}"}

    try:
        target = _resolve_repo_path(relative_path)
    except ValueError as exc:
        return {"error": f"Akses ditolak: {exc}"}

    if _is_blocked_path(target):
        return {"error": "Akses ditolak: file sensitif atau direktori dikecualikan."}

    if not target.is_file():
        return {"error": f"File tidak ditemukan: {relative_path}"}

    safe_limit = max(500, min(int(max_chars), 20000))
    content = target.read_text(encoding="utf-8", errors="replace")
    return {
        "path": str(target.relative_to(REPO_ROOT)),
        "truncated": len(content) > safe_limit,
        "content": content[:safe_limit],
    }


TOOL_MAP = {
    "list_repo_files": list_repo_files,
    "read_repo_file": read_repo_file,
}


def build_config() -> dict:
    """Bangun konfigurasi Live API sesuai struktur main.py dengan tambahan tools mentor."""
    return {
        "response_modalities": ["AUDIO"],
        "system_instruction": MENTOR_SYSTEM_INSTRUCTION,
        "output_audio_transcription": {},
        "input_audio_transcription": {},
        "tools": [list_repo_files, read_repo_file],
    }


async def handle_tool_calls(session, tool_call) -> None:
    """Eksekusi function calls dari Gemini Live session dan kirim FunctionResponse balik."""
    if not tool_call or not getattr(tool_call, "function_calls", None):
        return

    responses = []
    for fc in tool_call.function_calls:
        fn = TOOL_MAP.get(fc.name)
        args = dict(fc.args or {})
        print(f"\n[TOOL] {fc.name}({args})", flush=True)
        if fn is None:
            result = {"error": f"Tool '{fc.name}' tidak dikenal."}
        else:
            try:
                result = await asyncio.to_thread(fn, **args)
            except Exception as exc:
                result = {"error": f"Gagal menjalankan {fc.name}: {exc}"}

        responses.append(
            types.FunctionResponse(
                id=fc.id,
                name=fc.name,
                response={"result": result},
            )
        )

    await session.send_tool_response(function_responses=responses)


def _open_audio_stream(**kwargs):
    with suppress_audio_stderr(suppress_audio_noise):
        return pya.open(**kwargs)


async def listen_audio():
    """Listens for audio and puts it into the mic audio queue."""
    global audio_stream
    mic_info = pya.get_default_input_device_info()
    audio_stream = await asyncio.to_thread(
        _open_audio_stream,
        format=FORMAT,
        channels=CHANNELS,
        rate=SEND_SAMPLE_RATE,
        input=True,
        input_device_index=mic_info["index"],
        frames_per_buffer=CHUNK_SIZE,
    )
    kwargs = {"exception_on_overflow": False} if __debug__ else {}
    while True:
        data = await asyncio.to_thread(audio_stream.read, CHUNK_SIZE, **kwargs)
        await audio_queue_mic.put({"data": data, "mime_type": "audio/pcm"})


async def send_realtime(session, half_duplex: bool = False):
    """Sends audio from the mic audio queue to the GenAI session."""
    while True:
        msg = await audio_queue_mic.get()
        if half_duplex and (is_playing_audio or not audio_queue_output.empty()):
            continue
        await session.send_realtime_input(audio=msg)


async def receive_audio(session):
    """Receives responses from GenAI, handles tool calls, and puts audio into the output queue."""
    last_was_input = False
    while True:
        turn = session.receive()
        async for response in turn:
            if getattr(response, "tool_call", None):
                await handle_tool_calls(session, response.tool_call)

            sc = response.server_content
            if not sc:
                continue
            if sc.model_turn:
                for part in sc.model_turn.parts:
                    if part.inline_data and isinstance(part.inline_data.data, bytes):
                        audio_queue_output.put_nowait(part.inline_data.data)
            if sc.output_transcription:
                if last_was_input:
                    print()
                    last_was_input = False
                t = sc.output_transcription.text
                print(t, end="", flush=True)
                if t.rstrip()[-1:] in ".!?":
                    print()
            if sc.input_transcription:
                if not last_was_input:
                    print()
                    last_was_input = True
                t = sc.input_transcription.text
                print(f"\033[3m{t}\033[0m", end="", flush=True)
                if t.rstrip()[-1:] in ".!?":
                    print()

        # Empty the queue on interruption to stop playback
        while not audio_queue_output.empty():
            try:
                audio_queue_output.get_nowait()
            except asyncio.QueueEmpty:
                break


async def play_audio():
    """Plays audio from the speaker audio queue."""
    global is_playing_audio
    stream = await asyncio.to_thread(
        _open_audio_stream,
        format=FORMAT,
        channels=CHANNELS,
        rate=RECEIVE_SAMPLE_RATE,
        output=True,
    )
    try:
        while True:
            bytestream = await audio_queue_output.get()
            is_playing_audio = True
            try:
                await asyncio.to_thread(stream.write, bytestream)
            finally:
                is_playing_audio = not audio_queue_output.empty()
    finally:
        is_playing_audio = False
        stream.close()


async def run(model: str = MODEL, no_noise: bool = False, half_duplex: bool = False):
    """Main function to run the voice mentor audio loop."""
    global pya, audio_stream, suppress_audio_noise
    suppress_audio_noise = no_noise
    client = genai.Client(http_options={"api_version": "v1beta"})
    config = build_config()

    with suppress_audio_stderr(suppress_audio_noise):
        pya = pyaudio.PyAudio()

    try:
        async with client.aio.live.connect(
            model=model, config=config
        ) as live_session:
            print(f"Connected to Gemini ({model}). Start speaking!")
            async with asyncio.TaskGroup() as tg:
                tg.create_task(send_realtime(live_session, half_duplex=half_duplex))
                tg.create_task(listen_audio())
                tg.create_task(receive_audio(live_session))
                tg.create_task(play_audio())
    except asyncio.CancelledError:
        pass
    finally:
        if audio_stream:
            audio_stream.close()
            audio_stream = None
        if pya:
            with suppress_audio_stderr(suppress_audio_noise):
                pya.terminate()
            pya = None
        print("\nConnection closed.")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Voice Mentor CLI untuk Banking-Microservices-Platform"
    )
    parser.add_argument(
        "--model",
        type=str,
        default=MODEL,
        help=f"Nama model Gemini Live API (default: {MODEL})",
    )
    parser.add_argument(
        "--no-noise",
        action="store_true",
        help="Tekan pesan stderr ALSA/JACK saat mengakses perangkat audio",
    )
    parser.add_argument(
        "--half-duplex",
        action="store_true",
        help="Bisukan pengiriman audio mic saat speaker sedang memutar untuk mencegah echo",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    try:
        asyncio.run(run(model=args.model, no_noise=args.no_noise, half_duplex=args.half_duplex))
    except KeyboardInterrupt:
        print("Interrupted by user.")
