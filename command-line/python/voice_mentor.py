import argparse
import asyncio
from pathlib import Path
import sys

from google import genai
from google.genai import types
import pyaudio

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ide_bridge  # noqa: E402
import tools  # noqa: E402

# --- pyaudio config ---
FORMAT = pyaudio.paInt16
CHANNELS = 1
SEND_SAMPLE_RATE = 16000
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE = 1024

pya = None

# --- Live API & mentor config (re-exported from tools.py) ---
MODEL = tools.MODEL
REPO_ROOT = tools.REPO_ROOT
EXCLUDED_PARTS = tools.EXCLUDED_PARTS
BLOCKED_NAMES = tools.BLOCKED_NAMES
BLOCKED_NAME_PREFIXES = tools.BLOCKED_NAME_PREFIXES
BLOCKED_SUFFIXES = tools.BLOCKED_SUFFIXES
MENTOR_SYSTEM_INSTRUCTION = tools.MENTOR_SYSTEM_INSTRUCTION
suppress_audio_stderr = tools.suppress_audio_stderr

audio_queue_output = asyncio.Queue()
audio_queue_mic = asyncio.Queue(maxsize=5)
audio_stream = None
suppress_audio_noise = False
is_playing_audio = False


def _is_blocked_path(target: Path) -> bool:
    return tools._is_blocked_path(target, repo_root=REPO_ROOT)


def _resolve_repo_path(relative_path: str) -> Path:
    return tools._resolve_repo_path(relative_path, repo_root=REPO_ROOT)


def list_repo_files(subpath: str = "") -> dict:
    """Daftar file di dalam repository Banking-Microservices-Platform."""
    return tools._list_repo_files_impl(subpath=subpath, repo_root=REPO_ROOT)


def read_repo_file(relative_path: str, max_chars: int = 8000) -> dict:
    """Baca isi file teks/kode di dalam repository Banking-Microservices-Platform."""
    return tools._read_repo_file_impl(
        relative_path=relative_path, max_chars=max_chars, repo_root=REPO_ROOT
    )


TOOL_MAP = {
    **tools.TOOL_MAP,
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
        "tools": list(tools.TOOL_MAP.values()),
    }


async def handle_tool_calls(session, tool_call) -> None:
    """Eksekusi function calls dari Gemini Live session dan kirim FunctionResponse balik."""
    if not tool_call or not getattr(tool_call, "function_calls", None):
        return

    ide_bridge.send_overlay({"type": "status", "state": "working"})
    try:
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
    finally:
        ide_bridge.send_overlay({"type": "status", "state": "listening"})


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
    overlay_proc = ide_bridge.ensure_overlay()
    try:
        asyncio.run(run(model=args.model, no_noise=args.no_noise, half_duplex=args.half_duplex))
    except KeyboardInterrupt:
        print("Interrupted by user.")
    finally:
        ide_bridge.stop_overlay(overlay_proc)
