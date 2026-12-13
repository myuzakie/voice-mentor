import argparse
import array
import asyncio
from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import signal
import sys
import threading
import time
import traceback

from google import genai
from google.genai import types
import pyaudio
from PyQt6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import voice_mentor  # noqa: E402

DEFAULT_MODEL = voice_mentor.MODEL

FORMAT = voice_mentor.FORMAT
CHANNELS = voice_mentor.CHANNELS
SEND_SAMPLE_RATE = voice_mentor.SEND_SAMPLE_RATE
RECEIVE_SAMPLE_RATE = voice_mentor.RECEIVE_SAMPLE_RATE
CHUNK_SIZE = voice_mentor.CHUNK_SIZE

HALF_DUPLEX_TAIL_MS = 600
BARGE_IN_GATE_ENABLED = True
BARGE_IN_LEVEL_THRESHOLD = 0.08
PLAYBACK_FRAMES_PER_BUFFER = 2048
JITTER_BUFFER_MS = 150
JITTER_BUFFER_BYTES = int(RECEIVE_SAMPLE_RATE * 2 * JITTER_BUFFER_MS / 1000)
DEBUG_LOG_PATH = Path.home() / ".cache" / "voice-mentor.log"

THEME = {
    "panel_width": 420,
    "panel_height": 620,
    "panel_radius": 24,
    "bg_panel": "#1b1b1d",
    "border_panel": "#2c2c2f",
    "bg_mentor_bubble": "#2a2a2d",
    "bg_user_bubble": "#34343a",
    "bg_tool_bubble": "#1e2530",
    "border_tool_bubble": "#2d3b4e",
    "text_tool": "#9cb8d9",
    "bg_input_pill": "#242428",
    "border_input_pill": "#35353a",
    "bg_send_btn": "#36363c",
    "bg_send_btn_hover": "#46464e",
    "text_primary": "#f3f4f6",
    "text_secondary": "#9ca3af",
    "text_muted": "#71717a",
    "mascot_red": "#d94b38",
    "mascot_eye": "#f5d7cf",
    "accent_pin": "#60a5fa",
    "status_connected": "#22c55e",
    "status_connecting": "#eab308",
    "status_disconnected": "#ef4444",
    "error_bg": "#2b1416",
    "error_border": "#7f1d1d",
    "error_text": "#fca5a5",
    "font_chat": "13px",
    "bubble_radius": 18,
    "bubble_padding": "12px 14px",
}


SETTINGS_PATH = Path.home() / ".config" / "voice-mentor" / "settings.json"


def _load_settings() -> dict:
    try:
        if SETTINGS_PATH.is_file():
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_settings(updates: dict) -> None:
    try:
        current = _load_settings()
        current.update(updates)
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps(current, indent=2), encoding="utf-8")
    except Exception:
        pass


def _resample_pcm16(data: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample buffer PCM 16-bit mono dari src_rate ke dst_rate dengan interpolasi linear."""
    if src_rate == dst_rate or src_rate <= 0 or dst_rate <= 0 or len(data) < 2:
        return data
    samples = array.array("h")
    samples.frombytes(data[: len(data) - (len(data) % 2)])
    n_in = len(samples)
    if n_in < 2:
        return data
    n_out = max(1, int(round(n_in * dst_rate / src_rate)))
    out = array.array("h")
    ratio = (n_in - 1) / max(1, n_out - 1)
    for i in range(n_out):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        if idx + 1 < n_in:
            val = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
        else:
            val = samples[idx]
        out.append(max(-32768, min(32767, int(round(val)))))
    return out.tobytes()


def _compute_pcm16_level(data: bytes) -> float:
    """Hitung level RMS ternormalisasi (0.0 - 1.0) dari buffer PCM 16-bit signed."""
    if len(data) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(data[: len(data) - (len(data) % 2)])
    if not samples:
        return 0.0
    sum_sq = sum(s * s for s in samples)
    rms = math.sqrt(sum_sq / len(samples))
    return min(1.0, rms / 8000.0)


class MentorBridge(QObject):
    status_changed = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    append_bubble = pyqtSignal(str, str)  # role: "user" | "mentor" | "tool", text
    stream_mentor_delta = pyqtSignal(str)
    mic_state_changed = pyqtSignal(bool)
    mic_level_changed = pyqtSignal(float, float)  # level, peak
    typing_changed = pyqtSignal(bool)


class LiveSessionWorker:
    """Menjalankan sesi Gemini Live API di background asyncio loop."""

    def __init__(
        self,
        model: str,
        bridge: MentorBridge,
        input_device_spec: str | None = None,
        half_duplex: bool = False,
        no_noise: bool = False,
        debug: bool = False,
    ):
        self.model = model
        self.bridge = bridge
        self.input_device_spec = input_device_spec
        self.half_duplex = half_duplex
        self.no_noise = no_noise
        self.debug = debug

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._mic_enabled = False
        self._is_playing_audio = False
        self._half_duplex_hold_until = 0.0
        self._mic_peak = 0.0
        self._requested_device_index: int | None = None
        self.active_device_index: int | None = None
        self.active_device_name: str | None = None
        self._session = None
        self._speaker_queue: queue.Queue[bytes] = queue.Queue()
        self._speaker_flush_event = threading.Event()
        self._speaker_turn_done = threading.Event()
        self._speaker_thread: threading.Thread | None = None
        self._reset_mentor_bubble = False
        self._pya: pyaudio.PyAudio | None = None

    def _debug_log(self, message: str) -> None:
        if not self.debug:
            return
        try:
            DEBUG_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            with DEBUG_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {message}\n")
        except Exception:
            pass

    def set_half_duplex(self, enabled: bool) -> None:
        self.half_duplex = enabled
        self._half_duplex_hold_until = 0.0
        _save_settings({"half_duplex": enabled})

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_thread, daemon=True)
        self._thread.start()

    def stop(self):
        self._mic_enabled = False
        self._mic_peak = 0.0
        self.bridge.mic_level_changed.emit(0.0, 0.0)
        self._stop_event.set()
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_all_tasks)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._terminate_pya()
        if self._thread and self._thread.is_alive():
            os._exit(0)

    def _terminate_pya(self):
        if self._pya is not None:
            try:
                with voice_mentor.suppress_audio_stderr(self.no_noise):
                    self._pya.terminate()
            except Exception:
                pass
            self._pya = None

    def _cancel_all_tasks(self):
        if not self._loop:
            return
        for task in asyncio.all_tasks(self._loop):
            task.cancel()

    def set_mic_enabled(self, enabled: bool):
        self._mic_enabled = enabled
        self.bridge.mic_state_changed.emit(enabled)
        if not enabled:
            self._mic_peak = 0.0
            self.bridge.mic_level_changed.emit(0.0, 0.0)

    def list_input_devices(self) -> list[tuple[int, str]]:
        """Kembalikan daftar (index, name) untuk semua device input (maxInputChannels > 0)."""
        pya = self._pya
        temp_pya = None
        if pya is None:
            with voice_mentor.suppress_audio_stderr(self.no_noise):
                temp_pya = pyaudio.PyAudio()
            pya = temp_pya
        try:
            devices = []
            for idx in range(pya.get_device_count()):
                info = pya.get_device_info_by_index(idx)
                if int(info.get("maxInputChannels", 0)) > 0:
                    devices.append((idx, str(info.get("name", f"Device {idx}"))))
            return devices
        finally:
            if temp_pya is not None:
                try:
                    with voice_mentor.suppress_audio_stderr(self.no_noise):
                        temp_pya.terminate()
                except Exception:
                    pass

    def _resolve_input_device(self) -> int | None:
        assert self._pya is not None
        devices = self.list_input_devices()
        if not devices:
            self.bridge.error_occurred.emit("Tidak ada device input mikrofon yang terdeteksi.")
            return None

        if self._requested_device_index is not None:
            for idx, name in devices:
                if idx == self._requested_device_index:
                    self.active_device_index = idx
                    self.active_device_name = name
                    return idx

        spec = self.input_device_spec
        if spec is not None:
            spec_str = spec.strip()
            if spec_str.lstrip("-").isdigit():
                wanted_idx = int(spec_str)
                for idx, name in devices:
                    if idx == wanted_idx:
                        self.active_device_index = idx
                        self.active_device_name = name
                        self._requested_device_index = idx
                        return idx
            else:
                needle = spec_str.lower()
                for idx, name in devices:
                    if needle in name.lower():
                        self.active_device_index = idx
                        self.active_device_name = name
                        self._requested_device_index = idx
                        return idx

            avail = "\n".join(f"  [{i}] {n}" for i, n in devices)
            self.bridge.error_occurred.emit(
                f"Device input '{spec}' tidak ditemukan.\nDevice input tersedia:\n{avail}"
            )
            return None

        saved_name = _load_settings().get("input_device_name")
        if isinstance(saved_name, str) and saved_name.strip():
            for idx, name in devices:
                if name == saved_name:
                    self.active_device_index = idx
                    self.active_device_name = name
                    self._requested_device_index = idx
                    return idx
            for idx, name in devices:
                if saved_name.lower() in name.lower():
                    self.active_device_index = idx
                    self.active_device_name = name
                    self._requested_device_index = idx
                    return idx

        default_info = self._pya.get_default_input_device_info()
        idx = int(default_info["index"])
        self.active_device_index = idx
        self.active_device_name = str(default_info.get("name", f"Device {idx}"))
        self._requested_device_index = idx
        return idx

    def switch_input_device(self, index: int, name: str) -> None:
        self._requested_device_index = index
        self.active_device_index = index
        self.active_device_name = name
        self._mic_peak = 0.0
        _save_settings({"input_device_name": name})

    def send_text_message(self, text: str):
        text = text.strip()
        if not text:
            return
        if not self._loop or not self._session:
            self.bridge.error_occurred.emit("Belum terhubung ke sesi Gemini Live. Klik Reconnect terlebih dahulu.")
            return
        self._reset_mentor_bubble = True
        self.bridge.append_bubble.emit("user", text)
        self.bridge.typing_changed.emit(True)
        asyncio.run_coroutine_threadsafe(
            self._session.send_realtime_input(text=text),
            self._loop,
        )

    def _run_thread(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            with voice_mentor.suppress_audio_stderr(self.no_noise):
                self._pya = pyaudio.PyAudio()
            self._loop.run_until_complete(self._main_async())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if sys.stderr is not None:
                try:
                    traceback.print_exc()
                except Exception:
                    pass
            full_err = f"{type(exc).__name__}: {exc}"
            self.bridge.error_occurred.emit(full_err)
            self.bridge.append_bubble.emit("tool", f"Koneksi/sesi error:\n{traceback.format_exc().strip()}")
        finally:
            self._terminate_pya()
            try:
                self._loop.close()
            except Exception:
                pass
            self._loop = None
            self.bridge.status_changed.emit("Disconnected")

    async def _main_async(self):
        if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            self.bridge.error_occurred.emit(
                "GEMINI_API_KEY belum diatur. Tambahkan GEMINI_API_KEY di ~/.config/voice-mentor/env lalu klik Reconnect."
            )
            return

        client = genai.Client(http_options={"api_version": "v1beta"})
        config = voice_mentor.build_config()
        while not self._speaker_queue.empty():
            try:
                self._speaker_queue.get_nowait()
            except queue.Empty:
                break
        self._speaker_flush_event.clear()
        self._speaker_turn_done.clear()

        self.bridge.error_occurred.emit("")
        self.bridge.status_changed.emit("Connecting...")
        async with client.aio.live.connect(model=self.model, config=config) as session:
            self._session = session
            self.bridge.status_changed.emit("Connected")

            self._speaker_thread = threading.Thread(
                target=self._speaker_thread_fn, daemon=True
            )
            self._speaker_thread.start()

            tasks = [
                asyncio.create_task(self._mic_loop(session)),
                asyncio.create_task(self._receive_loop(session)),
            ]
            try:
                await asyncio.gather(*tasks)
            finally:
                for t in tasks:
                    t.cancel()
                self._session = None
                self._speaker_flush_event.set()
                if self._speaker_thread and self._speaker_thread.is_alive():
                    self._speaker_thread.join(timeout=1.5)
                self._speaker_thread = None

    async def _mic_loop(self, session):
        assert self._pya is not None
        while not self._stop_event.is_set():
            dev_idx = self._resolve_input_device()
            if dev_idx is None:
                await asyncio.sleep(0.25)
                continue

            stream = None
            stream_rate = SEND_SAMPLE_RATE
            try:
                with voice_mentor.suppress_audio_stderr(self.no_noise):
                    try:
                        stream = await asyncio.to_thread(
                            self._pya.open,
                            format=FORMAT,
                            channels=CHANNELS,
                            rate=SEND_SAMPLE_RATE,
                            input=True,
                            input_device_index=dev_idx,
                            frames_per_buffer=CHUNK_SIZE,
                        )
                    except Exception:
                        dev_info = self._pya.get_device_info_by_index(dev_idx)
                        stream_rate = max(8000, int(round(dev_info.get("defaultSampleRate", SEND_SAMPLE_RATE))))
                        stream = await asyncio.to_thread(
                            self._pya.open,
                            format=FORMAT,
                            channels=CHANNELS,
                            rate=stream_rate,
                            input=True,
                            input_device_index=dev_idx,
                            frames_per_buffer=CHUNK_SIZE,
                        )
            except Exception as exc:
                self.bridge.error_occurred.emit(
                    f"Gagal membuka stream mikrofon ({self.active_device_name or dev_idx}): {exc}"
                )
                while not self._stop_event.is_set() and self._requested_device_index == dev_idx:
                    await asyncio.sleep(0.25)
                continue

            try:
                while not self._stop_event.is_set() and self._requested_device_index == dev_idx:
                    data = await asyncio.to_thread(
                        stream.read, CHUNK_SIZE, exception_on_overflow=False
                    )
                    if not self._mic_enabled:
                        self._mic_peak *= 0.85
                        self.bridge.mic_level_changed.emit(0.0, self._mic_peak)
                        await asyncio.sleep(0.02)
                        continue

                    output_active = self._is_playing_audio or not self._speaker_queue.empty()
                    if self.half_duplex:
                        if output_active or time.monotonic() < self._half_duplex_hold_until:
                            self._mic_peak *= 0.85
                            self.bridge.mic_level_changed.emit(0.0, self._mic_peak)
                            continue

                    send_data = _resample_pcm16(data, stream_rate, SEND_SAMPLE_RATE)
                    level = _compute_pcm16_level(send_data)
                    if (
                        not self.half_duplex
                        and BARGE_IN_GATE_ENABLED
                        and output_active
                        and level < BARGE_IN_LEVEL_THRESHOLD
                    ):
                        self._mic_peak *= 0.85
                        self.bridge.mic_level_changed.emit(0.0, self._mic_peak)
                        continue

                    self._mic_peak = max(level, self._mic_peak * 0.92)
                    self.bridge.mic_level_changed.emit(level, self._mic_peak)
                    await session.send_realtime_input(
                        audio={"data": send_data, "mime_type": "audio/pcm"}
                    )
            finally:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass

    async def _receive_loop(self, session):
        started_mentor_bubble = False
        marked_interrupted = False

        while not self._stop_event.is_set():
            async for response in session.receive():
                if self._reset_mentor_bubble:
                    started_mentor_bubble = False
                    marked_interrupted = False
                    self._reset_mentor_bubble = False

                tool_call = getattr(response, "tool_call", None)
                if tool_call and getattr(tool_call, "function_calls", None):
                    self.bridge.typing_changed.emit(True)
                    fn_responses = []
                    for fc in tool_call.function_calls:
                        args = dict(fc.args or {})
                        self.bridge.append_bubble.emit("tool", f"{fc.name}({args})")
                        fn = voice_mentor.TOOL_MAP.get(fc.name)
                        if fn is None:
                            res = {"error": f"Tool '{fc.name}' tidak dikenal."}
                        else:
                            try:
                                res = await asyncio.to_thread(fn, **args)
                            except Exception as exc:
                                res = {"error": f"Gagal menjalankan {fc.name}: {exc}"}
                        fn_responses.append(
                            types.FunctionResponse(
                                id=fc.id,
                                name=fc.name,
                                response={"result": res},
                            )
                        )
                    await session.send_tool_response(function_responses=fn_responses)

                sc = getattr(response, "server_content", None)
                if not sc:
                    continue

                if getattr(sc, "interrupted", False):
                    qsize = self._speaker_queue.qsize()
                    self._debug_log(f"event=interrupted output_queue_size={qsize}")
                    while not self._speaker_queue.empty():
                        try:
                            self._speaker_queue.get_nowait()
                        except queue.Empty:
                            break
                    self._speaker_flush_event.set()
                    if started_mentor_bubble and not marked_interrupted:
                        self.bridge.stream_mentor_delta.emit(" …")
                        marked_interrupted = True
                    self.bridge.typing_changed.emit(False)

                if sc.model_turn:
                    for part in sc.model_turn.parts:
                        if part.inline_data and isinstance(part.inline_data.data, bytes):
                            self._speaker_turn_done.clear()
                            self._speaker_queue.put_nowait(part.inline_data.data)

                if sc.output_transcription and sc.output_transcription.text:
                    txt = sc.output_transcription.text
                    self.bridge.typing_changed.emit(False)
                    if not started_mentor_bubble:
                        self.bridge.append_bubble.emit("mentor", "")
                        started_mentor_bubble = True
                        marked_interrupted = False
                    self.bridge.stream_mentor_delta.emit(txt)

                if sc.turn_complete:
                    qsize = self._speaker_queue.qsize()
                    self._debug_log(f"event=turn_complete output_queue_size={qsize}")
                    self._speaker_turn_done.set()
                    started_mentor_bubble = False
                    marked_interrupted = False
                    self.bridge.typing_changed.emit(False)

    def _speaker_thread_fn(self):
        assert self._pya is not None
        with voice_mentor.suppress_audio_stderr(self.no_noise):
            stream = self._pya.open(
                format=FORMAT,
                channels=CHANNELS,
                rate=RECEIVE_SAMPLE_RATE,
                output=True,
                frames_per_buffer=PLAYBACK_FRAMES_PER_BUFFER,
            )
        pre_roll = bytearray()
        primed = False
        first_chunk_at = 0.0
        try:
            while not self._stop_event.is_set() and self._session is not None:
                if self._speaker_flush_event.is_set():
                    self._speaker_flush_event.clear()
                    pre_roll.clear()
                    primed = False
                    self._is_playing_audio = False
                    while not self._speaker_queue.empty():
                        try:
                            self._speaker_queue.get_nowait()
                        except queue.Empty:
                            break
                    try:
                        stream.stop_stream()
                        stream.start_stream()
                    except Exception:
                        pass
                    continue

                try:
                    chunk = self._speaker_queue.get(timeout=0.04)
                except queue.Empty:
                    if primed and self._is_playing_audio:
                        self._is_playing_audio = False
                        primed = False
                        self._half_duplex_hold_until = time.monotonic() + (HALF_DUPLEX_TAIL_MS / 1000.0)
                    elif pre_roll and (
                        self._speaker_turn_done.is_set()
                        or (time.monotonic() - first_chunk_at) >= (JITTER_BUFFER_MS / 1000.0)
                    ):
                        primed = True
                        self._is_playing_audio = True
                        stream.write(bytes(pre_roll))
                        pre_roll.clear()
                    continue

                if not primed:
                    if not pre_roll:
                        first_chunk_at = time.monotonic()
                    pre_roll.extend(chunk)
                    while not self._speaker_queue.empty():
                        try:
                            pre_roll.extend(self._speaker_queue.get_nowait())
                        except queue.Empty:
                            break
                    if (
                        len(pre_roll) >= JITTER_BUFFER_BYTES
                        or self._speaker_turn_done.is_set()
                        or (time.monotonic() - first_chunk_at) >= (JITTER_BUFFER_MS / 1000.0)
                    ):
                        primed = True
                        self._is_playing_audio = True
                        stream.write(bytes(pre_roll))
                        pre_roll.clear()
                else:
                    buf = bytearray(chunk)
                    while not self._speaker_queue.empty():
                        try:
                            buf.extend(self._speaker_queue.get_nowait())
                        except queue.Empty:
                            break
                    self._is_playing_audio = True
                    stream.write(bytes(buf))
        finally:
            self._is_playing_audio = False
            self._half_duplex_hold_until = time.monotonic() + (HALF_DUPLEX_TAIL_MS / 1000.0)
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass


def _draw_mascot(painter: QPainter, size: int) -> None:
    """Gambar maskot merah konsisten untuk avatar header (36px) dan bubble dock (72px)."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = float(size)
    poly = QPolygonF([
        QPointF(s * 0.50, s * 0.10),
        QPointF(s * 0.90, s * 0.78),
        QPointF(s * 0.50, s * 0.90),
        QPointF(s * 0.10, s * 0.78),
    ])
    painter.setBrush(QColor(THEME["mascot_red"]))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawPolygon(poly)

    painter.setBrush(QColor(THEME["mascot_eye"]))
    eye_w = max(3.0, s * 0.09)
    eye_h = max(4.5, s * 0.145)
    eye_y = s * 0.43
    painter.drawEllipse(QRectF(s * 0.35 - eye_w / 2, eye_y, eye_w, eye_h))
    painter.drawEllipse(QRectF(s * 0.65 - eye_w / 2, eye_y, eye_w, eye_h))
    painter.restore()


class MascotAvatar(QWidget):
    """Avatar maskot merah 36px di header panel."""

    def __init__(self, size: int = 36, parent=None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)

    def paintEvent(self, _event):
        painter = QPainter(self)
        _draw_mascot(painter, self._size)


class IconButton(QPushButton):
    """Tombol ikon vektor berbasis QPainter tanpa emoji."""

    def __init__(self, kind: str, size: int = 30, parent=None):
        super().__init__(parent)
        self.kind = kind
        self._size = size
        self._active = False
        self._hovered = False
        self._pulse_phase = 0.0
        self._pulse_dir = 1
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(45)
        self._pulse_timer.timeout.connect(self._tick_pulse)
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def set_active(self, active: bool) -> None:
        self._active = active
        if self.kind == "mic":
            if active:
                self._pulse_timer.start()
            else:
                self._pulse_timer.stop()
                self._pulse_phase = 0.0
        self.update()

    def _tick_pulse(self) -> None:
        self._pulse_phase += 0.08 * self._pulse_dir
        if self._pulse_phase >= 1.0:
            self._pulse_phase = 1.0
            self._pulse_dir = -1
        elif self._pulse_phase <= 0.0:
            self._pulse_phase = 0.0
            self._pulse_dir = 1
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0

        # Background
        if self.kind == "send":
            bg = THEME["bg_send_btn_hover"] if self._hovered else THEME["bg_send_btn"]
            painter.setBrush(QColor(bg))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))
        elif self.kind == "plus":
            bg = "#2c2c31" if self._hovered else "#222226"
            painter.setBrush(QColor(bg))
            painter.setPen(QPen(QColor(THEME["border_panel"]), 1.2))
            painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))
        elif self.kind == "mic" and self._active:
            ring_alpha = int(45 + 75 * self._pulse_phase)
            painter.setBrush(QColor(217, 75, 56, ring_alpha))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(0, 0, w, h))
            painter.setBrush(QColor(THEME["mascot_red"]))
            painter.drawEllipse(QRectF(3, 3, w - 6, h - 6))
        elif self._hovered:
            painter.setBrush(QColor(255, 255, 255, 22))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

        # Stroke color
        if self.kind == "pin" and self._active:
            fg = QColor(THEME["accent_pin"])
        elif self.kind == "mic" and self._active:
            fg = QColor("#ffffff")
        elif self._hovered:
            fg = QColor(THEME["text_primary"])
        else:
            fg = QColor(THEME["text_secondary"])

        pen = QPen(fg, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        if self.kind == "pin":
            # Diagonal pushpin
            painter.drawLine(QPointF(cx + 2, cy - 6), QPointF(cx + 6, cy - 2))
            painter.drawLine(QPointF(cx + 4, cy - 4), QPointF(cx - 1, cy + 1))
            painter.drawLine(QPointF(cx - 4, cy - 1), QPointF(cx + 1, cy + 4))
            painter.drawLine(QPointF(cx - 2, cy + 2), QPointF(cx - 6, cy + 6))
        elif self.kind == "menu":
            painter.setBrush(fg)
            painter.setPen(Qt.PenStyle.NoPen)
            for dx in (-5.0, 0.0, 5.0):
                painter.drawEllipse(QRectF(cx + dx - 1.4, cy - 1.4, 2.8, 2.8))
        elif self.kind == "close":
            r = 4.8
            painter.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            painter.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))
        elif self.kind == "plus":
            r = 5.0
            painter.drawLine(QPointF(cx - r, cy), QPointF(cx + r, cy))
            painter.drawLine(QPointF(cx, cy - r), QPointF(cx, cy + r))
        elif self.kind == "send":
            painter.drawLine(QPointF(cx, cy + 5.5), QPointF(cx, cy - 5.5))
            painter.drawLine(QPointF(cx - 4.5, cy - 1.0), QPointF(cx, cy - 5.5))
            painter.drawLine(QPointF(cx + 4.5, cy - 1.0), QPointF(cx, cy - 5.5))
        elif self.kind == "mic":
            painter.drawRoundedRect(QRectF(cx - 3.2, cy - 7.5, 6.4, 9.5), 3.2, 3.2)
            painter.drawArc(QRectF(cx - 6.0, cy - 4.5, 12.0, 10.0), 180 * 16, 180 * 16)
            painter.drawLine(QPointF(cx, cy + 5.5), QPointF(cx, cy + 8.5))
            painter.drawLine(QPointF(cx - 3.5, cy + 8.5), QPointF(cx + 3.5, cy + 8.5))


class StatusIndicator(QWidget):
    """Subjudul status dengan titik warna (hijau/kuning/merah) dan chevron."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status = "Connecting..."
        self._dot_color = QColor(THEME["status_connecting"])
        self.setFixedHeight(18)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._dot_spacer = QWidget()
        self._dot_spacer.setFixedSize(10, 14)

        self._label = QLabel(self._status)
        self._label.setStyleSheet(
            f"font-size: 11px; color: {THEME['text_secondary']}; border: none; background: transparent;"
        )

        self._chevron_spacer = QWidget()
        self._chevron_spacer.setFixedSize(10, 14)

        layout.addWidget(self._dot_spacer)
        layout.addWidget(self._label)
        layout.addWidget(self._chevron_spacer)
        layout.addStretch()

    def set_status(self, status: str) -> None:
        self._status = status
        self._label.setText(status)
        if status == "Connected":
            self._dot_color = QColor(THEME["status_connected"])
        elif status == "Disconnected":
            self._dot_color = QColor(THEME["status_disconnected"])
        else:
            self._dot_color = QColor(THEME["status_connecting"])
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        dot_pos = self._dot_spacer.pos()
        painter.setBrush(self._dot_color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QRectF(dot_pos.x() + 1, dot_pos.y() + 4, 7, 7))

        chev_pos = self._chevron_spacer.pos()
        pen = QPen(QColor(THEME["text_muted"]), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cx = chev_pos.x() + 4.0
        cy = chev_pos.y() + 7.5
        painter.drawLine(QPointF(cx - 3, cy - 1.5), QPointF(cx, cy + 1.5))
        painter.drawLine(QPointF(cx, cy + 1.5), QPointF(cx + 3, cy - 1.5))


class ToolBubble(QFrame):
    """Bubble tool kecil monospace abu-biru yang bisa diciutkan/dibuka."""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self._expanded = False
        first_line = text.splitlines()[0] if text else "tool"
        summary = first_line if len(first_line) <= 44 else first_line[:41] + "..."

        self.setStyleSheet(
            f"""
            QFrame {{
                background-color: {THEME['bg_tool_bubble']};
                border: 1px solid {THEME['border_tool_bubble']};
                border-radius: 12px;
            }}
            """
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)

        self._toggle_btn = QPushButton(f"▸ {summary}")
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setStyleSheet(
            f"""
            QPushButton {{
                background: transparent;
                border: none;
                color: {THEME['text_tool']};
                font-family: monospace;
                font-size: 11px;
                text-align: left;
                padding: 0;
            }}
            """
        )
        self._toggle_btn.clicked.connect(lambda: self._toggle(summary))

        self._detail_lbl = QLabel(text)
        self._detail_lbl.setWordWrap(True)
        self._detail_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._detail_lbl.setStyleSheet(
            f"color: {THEME['text_tool']}; font-family: monospace; font-size: 11px; border: none; background: transparent;"
        )
        self._detail_lbl.setVisible(False)

        layout.addWidget(self._toggle_btn)
        layout.addWidget(self._detail_lbl)

    def _toggle(self, summary: str) -> None:
        self._expanded = not self._expanded
        self._detail_lbl.setVisible(self._expanded)
        prefix = "▾" if self._expanded else "▸"
        self._toggle_btn.setText(f"{prefix} {summary}")


class TypingIndicator(QWidget):
    """Indikator mengetik tiga titik saat model memproses atau memanggil tool."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._step = 0
        self.setFixedSize(64, 34)
        self._timer = QTimer(self)
        self._timer.setInterval(260)
        self._timer.timeout.connect(self._advance)
        self.setVisible(False)

    def set_active(self, active: bool) -> None:
        self.setVisible(active)
        if active:
            self._timer.start()
        else:
            self._timer.stop()

    def _advance(self) -> None:
        self._step = (self._step + 1) % 3
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(THEME["bg_mentor_bubble"]))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 16, 16)

        for i in range(3):
            alpha = 230 if i == self._step else 95
            painter.setBrush(QColor(229, 231, 235, alpha))
            x = 15 + i * 14
            y = 14 if i == self._step else 15
            painter.drawEllipse(QRectF(x, y, 6, 6))


class MascotBubble(QWidget):
    """Maskot docked 72px di tepi kanan layar."""

    clicked = pyqtSignal()

    def __init__(self, size: int = 72, parent=None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._drag_offset: QPoint | None = None
        self._press_global: QPoint | None = None

    def paintEvent(self, _event):
        painter = QPainter(self)
        _draw_mascot(painter, self._size)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            handle = self.window().windowHandle()
            if handle is not None and handle.startSystemMove():
                self._drag_offset = None
            else:
                self._drag_offset = self._press_global - self.window().pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            moved = (
                (event.globalPosition().toPoint() - self._press_global).manhattanLength()
                if self._press_global is not None
                else 0
            )
            self._drag_offset = None
            self._press_global = None
            if moved < 6:
                self.clicked.emit()
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(_dark_menu_style())
        open_act = menu.addAction("Buka panel")
        quit_act = menu.addAction("Keluar")
        action = menu.exec(event.globalPos())
        win = self.window()
        if action == open_act and hasattr(win, "show_panel"):
            win.show_panel()
        elif action == quit_act:
            QApplication.quit()


def _dark_menu_style() -> str:
    return f"""
        QMenu {{
            background-color: {THEME['bg_panel']};
            color: {THEME['text_primary']};
            border: 1px solid {THEME['border_panel']};
            border-radius: 10px;
            padding: 6px;
        }}
        QMenu::item {{ padding: 6px 14px; border-radius: 6px; }}
        QMenu::item:selected {{ background-color: #2f2f35; }}
    """


def build_mascot_icon(size: int = 128) -> QIcon:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    _draw_mascot(painter, size)
    painter.end()
    return QIcon(pixmap)


class MascotDock(QWidget):
    """Dock kanan berisi maskot 72px dan tombol '+' di bawahnya."""

    toggled = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.mascot = MascotBubble(size=72)
        self.mascot.clicked.connect(self.toggled.emit)

        self.plus_btn = IconButton("plus", size=28)
        self.plus_btn.setToolTip("Buka / Tutup Panel Mentor")
        self.plus_btn.clicked.connect(self.toggled.emit)

        layout.addWidget(self.mascot, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.plus_btn, alignment=Qt.AlignmentFlag.AlignHCenter)


class MicLevelBar(QWidget):
    """Bar level mic dengan indikator peak sederhana untuk mendeteksi device hening."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._level = 0.0
        self._peak = 0.0
        self.setFixedHeight(5)
        self.setToolTip("Level mic: 0% (peak: 0%)")

    def set_levels(self, level: float, peak: float) -> None:
        self._level = max(0.0, min(1.0, level))
        self._peak = max(0.0, min(1.0, peak))
        self.setToolTip(f"Level mic: {int(self._level * 100)}% (peak: {int(self._peak * 100)}%)")
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        painter.setBrush(QColor("#252529"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(0, 0, w, h), 2.5, 2.5)

        if self._level > 0.0:
            painter.setBrush(QColor(THEME["mascot_red"]))
            painter.drawRoundedRect(QRectF(0, 0, max(3.0, w * self._level), h), 2.5, 2.5)

        if self._peak > 0.02:
            px = min(w - 2.0, max(0.0, w * self._peak - 1.0))
            painter.setBrush(QColor("#f5d7cf"))
            painter.drawRect(QRectF(px, 0, 2.0, h))


class FloatingMentorWindow(QWidget):
    def __init__(self, worker: LiveSessionWorker, bridge: MentorBridge):
        super().__init__()
        self.worker = worker
        self.bridge = bridge
        self._pinned = True
        self._current_mentor_label: QLabel | None = None
        self._drag_pos: QPoint | None = None
        self._scroll_anim: QPropertyAnimation | None = None

        self._init_flags()
        self._build_ui()
        self._connect_signals()

    def _init_flags(self):
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._pinned:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def _build_ui(self):
        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(16, 16, 12, 16)
        root_layout.setSpacing(12)

        self.drawer = QFrame()
        self.drawer.setFixedSize(THEME["panel_width"], THEME["panel_height"])
        self.drawer.setStyleSheet(
            f"""
            QFrame#mentorPanel {{
                background-color: {THEME['bg_panel']};
                border: 1px solid {THEME['border_panel']};
                border-radius: {THEME['panel_radius']}px;
                color: {THEME['text_primary']};
            }}
            """
        )
        self.drawer.setObjectName("mentorPanel")

        shadow = QGraphicsDropShadowEffect(self.drawer)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 150))
        self.drawer.setGraphicsEffect(shadow)

        drawer_layout = QVBoxLayout(self.drawer)
        drawer_layout.setContentsMargins(18, 16, 18, 14)
        drawer_layout.setSpacing(10)

        # Header
        header = QHBoxLayout()
        header.setSpacing(10)

        avatar = MascotAvatar(size=36)
        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        title = QLabel("Banking Repo Mentor")
        title.setStyleSheet(
            f"font-size: 15px; font-weight: 700; color: {THEME['text_primary']}; border: none; background: transparent;"
        )
        self.status_indicator = StatusIndicator()
        title_box.addWidget(title)
        title_box.addWidget(self.status_indicator)

        self.reconnect_btn = QPushButton("Reconnect")
        self.reconnect_btn.setFixedHeight(26)
        self.reconnect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reconnect_btn.setToolTip("Sambungkan ulang ke Gemini Live")
        self.reconnect_btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: {THEME['error_bg']};
                color: {THEME['error_text']};
                border-radius: 10px;
                border: 1px solid {THEME['error_border']};
                padding: 0 10px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton:hover {{ background-color: #3f181c; }}
            """
        )
        self.reconnect_btn.clicked.connect(self._on_reconnect)
        self.reconnect_btn.setVisible(False)

        self.pin_btn = IconButton("pin", size=30)
        self.pin_btn.setToolTip("Toggle Always on Top")
        self.pin_btn.set_active(self._pinned)
        self.pin_btn.clicked.connect(self._toggle_pin)

        self.menu_btn = IconButton("menu", size=30)
        self.menu_btn.setToolTip("Menu")
        self.menu_btn.clicked.connect(self._open_menu)

        close_btn = IconButton("close", size=30)
        close_btn.setToolTip("Kecilkan ke maskot")
        close_btn.clicked.connect(self._toggle_drawer)

        header.addWidget(avatar)
        header.addLayout(title_box)
        header.addStretch()
        header.addWidget(self.reconnect_btn)
        header.addWidget(self.pin_btn)
        header.addWidget(self.menu_btn)
        header.addWidget(close_btn)
        drawer_layout.addLayout(header)

        # Error banner (lengkap, word-wrap)
        self.error_lbl = QLabel("")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.error_lbl.setStyleSheet(
            f"""
            background-color: {THEME['error_bg']};
            color: {THEME['error_text']};
            border: 1px solid {THEME['error_border']};
            border-radius: 12px;
            padding: 8px 12px;
            font-size: 11px;
            """
        )
        self.error_lbl.setVisible(False)
        drawer_layout.addWidget(self.error_lbl)

        # Chat area
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(
            """
            QScrollArea { border: none; background: transparent; }
            QScrollBar:vertical { background: transparent; width: 6px; margin: 2px; }
            QScrollBar::handle:vertical { background: #38383e; border-radius: 3px; min-height: 24px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            """
        )
        self.chat_container = QWidget()
        self.chat_container.setStyleSheet("background: transparent;")
        self.chat_layout = QVBoxLayout(self.chat_container)
        self.chat_layout.setContentsMargins(2, 4, 4, 4)
        self.chat_layout.setSpacing(10)
        self.chat_layout.addStretch()

        self.typing_indicator = TypingIndicator()
        self.chat_layout.addWidget(self.typing_indicator, alignment=Qt.AlignmentFlag.AlignLeft)

        self.scroll.setWidget(self.chat_container)
        drawer_layout.addWidget(self.scroll, stretch=1)

        # Footer input pill + send button
        input_row = QHBoxLayout()
        input_row.setSpacing(8)

        input_pill = QFrame()
        input_pill.setFixedHeight(48)
        input_pill.setObjectName("inputPill")
        input_pill.setStyleSheet(
            f"""
            QFrame#inputPill {{
                background-color: {THEME['bg_input_pill']};
                border: 1px solid {THEME['border_input_pill']};
                border-radius: 24px;
            }}
            """
        )
        pill_layout = QHBoxLayout(input_pill)
        pill_layout.setContentsMargins(16, 4, 6, 4)
        pill_layout.setSpacing(6)

        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("Tanya kode atau klik mic...")
        self.input_box.setStyleSheet(
            f"""
            QLineEdit {{
                background: transparent;
                border: none;
                color: {THEME['text_primary']};
                font-size: 13px;
            }}
            """
        )
        self.input_box.returnPressed.connect(self._on_send_text)

        self.mic_btn = IconButton("mic", size=34)
        self.mic_btn.setCheckable(True)
        self.mic_btn.setToolTip("Aktifkan / Matikan Mikrofon")
        self.mic_btn.clicked.connect(self._on_toggle_mic)

        pill_layout.addWidget(self.input_box, stretch=1)
        pill_layout.addWidget(self.mic_btn)

        send_btn = IconButton("send", size=44)
        send_btn.setToolTip("Kirim teks")
        send_btn.clicked.connect(self._on_send_text)

        input_row.addWidget(input_pill, stretch=1)
        input_row.addWidget(send_btn)
        drawer_layout.addLayout(input_row)

        self.mic_level_bar = MicLevelBar()
        drawer_layout.addWidget(self.mic_level_bar)

        mode_label = "half-duplex" if self.worker.half_duplex else "full-duplex"
        self.meta_lbl = QLabel(f"{self.worker.model} · {mode_label}")
        self.meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.meta_lbl.setStyleSheet(
            f"font-size: 11px; color: {THEME['text_muted']}; border: none; background: transparent;"
        )
        drawer_layout.addWidget(self.meta_lbl)

        self.dock = MascotDock()
        self.dock.toggled.connect(self._toggle_drawer)

        root_layout.addWidget(self.drawer)
        root_layout.addWidget(self.dock, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.add_bubble("mentor", "Siap membedah Banking-Microservices-Platform. Nyalakan mic atau ketik pertanyaan.")

    def _connect_signals(self):
        self.bridge.status_changed.connect(self._on_status_changed)
        self.bridge.error_occurred.connect(self._on_error_occurred)
        self.bridge.append_bubble.connect(self.add_bubble)
        self.bridge.stream_mentor_delta.connect(self._on_mentor_delta)
        self.bridge.mic_state_changed.connect(self._sync_mic_ui)
        self.bridge.mic_level_changed.connect(self._on_mic_level)
        self.bridge.typing_changed.connect(self._on_typing_changed)

    def _on_status_changed(self, status: str):
        self.status_indicator.set_status(status)
        self.reconnect_btn.setVisible(status == "Disconnected")
        if status == "Disconnected":
            self.typing_indicator.set_active(False)

    def _on_error_occurred(self, err: str):
        if err:
            self.error_lbl.setText(err)
            self.error_lbl.setVisible(True)
            self.typing_indicator.set_active(False)
        else:
            self.error_lbl.clear()
            self.error_lbl.setVisible(False)

    def _on_reconnect(self):
        self._on_error_occurred("")
        self.worker.start()

    def _on_mic_level(self, level: float, peak: float):
        self.mic_level_bar.set_levels(level, peak)

    def _on_typing_changed(self, active: bool):
        self.typing_indicator.set_active(active)
        if active:
            self._scroll_to_bottom()

    def _open_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet(_dark_menu_style())
        reconnect_act = menu.addAction("Reconnect")

        mic_menu = menu.addMenu("Mikrofon")
        mic_menu.setStyleSheet(_dark_menu_style())
        mic_actions = {}
        try:
            devices = self.worker.list_input_devices()
        except Exception:
            devices = []
        if not devices:
            empty_act = mic_menu.addAction("(Tidak ada device input)")
            empty_act.setEnabled(False)
        else:
            for idx, name in devices:
                act = mic_menu.addAction(f"[{idx}] {name}")
                act.setCheckable(True)
                act.setChecked(idx == self.worker.active_device_index)
                mic_actions[act] = (idx, name)

        half_duplex_act = menu.addAction("Half-duplex")
        half_duplex_act.setCheckable(True)
        half_duplex_act.setChecked(self.worker.half_duplex)

        clear_act = menu.addAction("Bersihkan Chat")
        hide_act = menu.addAction("Sembunyikan ke maskot")
        menu.addSeparator()
        quit_act = menu.addAction("Keluar")
        action = menu.exec(self.menu_btn.mapToGlobal(QPoint(0, self.menu_btn.height() + 4)))
        if action in mic_actions:
            idx, name = mic_actions[action]
            self.worker.switch_input_device(idx, name)
        elif action == half_duplex_act:
            self.worker.set_half_duplex(half_duplex_act.isChecked())
            self._update_meta_label()
        elif action == reconnect_act:
            self._on_reconnect()
        elif action == clear_act:
            self._clear_chat()
        elif action == hide_act:
            self.hide_to_mascot()
        elif action == quit_act:
            QApplication.quit()

    def _update_meta_label(self):
        mode_label = "half-duplex" if self.worker.half_duplex else "full-duplex"
        self.meta_lbl.setText(f"{self.worker.model} · {mode_label}")

    def show_panel(self):
        self.drawer.setVisible(True)
        self.adjustSize()
        self.show()
        self.raise_()
        self.activateWindow()

    def hide_to_mascot(self):
        self.drawer.setVisible(False)
        self.adjustSize()

    def _clear_chat(self):
        self._current_mentor_label = None
        while self.chat_layout.count() > 2:
            item = self.chat_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _toggle_pin(self):
        self._pinned = not self._pinned
        self.pin_btn.set_active(self._pinned)
        pos = self.pos()
        self._init_flags()
        self.move(pos)
        self.show()

    def _toggle_drawer(self):
        self.drawer.setVisible(not self.drawer.isVisible())
        self.adjustSize()

    def _on_toggle_mic(self):
        self.worker.set_mic_enabled(self.mic_btn.isChecked())

    def _sync_mic_ui(self, active: bool):
        self.mic_btn.setChecked(active)
        self.mic_btn.set_active(active)

    def _on_send_text(self):
        txt = self.input_box.text().strip()
        if not txt:
            return
        self.input_box.clear()
        self.worker.send_text_message(txt)

    def add_bubble(self, role: str, text: str):
        insert_idx = max(0, self.chat_layout.count() - 2)
        if role == "tool":
            bubble = ToolBubble(text)
            self.chat_layout.insertWidget(insert_idx, bubble, alignment=Qt.AlignmentFlag.AlignLeft)
            self._current_mentor_label = None
            self._scroll_to_bottom()
            return

        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        if role == "user":
            lbl.setStyleSheet(
                f"""
                background-color: {THEME['bg_user_bubble']};
                color: {THEME['text_primary']};
                border-radius: {THEME['bubble_radius']}px;
                padding: {THEME['bubble_padding']};
                font-size: {THEME['font_chat']};
                margin-left: 56px;
                """
            )
            align = Qt.AlignmentFlag.AlignRight
            self._current_mentor_label = None
        else:
            lbl.setStyleSheet(
                f"""
                background-color: {THEME['bg_mentor_bubble']};
                color: {THEME['text_primary']};
                border-radius: {THEME['bubble_radius']}px;
                padding: {THEME['bubble_padding']};
                font-size: {THEME['font_chat']};
                margin-right: 36px;
                """
            )
            align = Qt.AlignmentFlag.AlignLeft
            self._current_mentor_label = lbl

        self.chat_layout.insertWidget(insert_idx, lbl, alignment=align)
        self._scroll_to_bottom()

    def _on_mentor_delta(self, delta: str):
        if self._current_mentor_label is None:
            self.add_bubble("mentor", delta)
            return
        self._current_mentor_label.setText(self._current_mentor_label.text() + delta)
        self._scroll_to_bottom()

    def _scroll_to_bottom(self):
        QTimer.singleShot(15, self._animate_scroll_to_bottom)

    def _animate_scroll_to_bottom(self):
        bar = self.scroll.verticalScrollBar()
        target = bar.maximum()
        if bar.value() >= target:
            return
        if self._scroll_anim is not None:
            self._scroll_anim.stop()
        anim = QPropertyAnimation(bar, b"value", self)
        anim.setDuration(140)
        anim.setStartValue(bar.value())
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.start()
        self._scroll_anim = anim

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            handle = self.windowHandle()
            if handle is not None and handle.startSystemMove():
                self._drag_pos = None
            else:
                self._drag_pos = event.globalPosition().toPoint() - self.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = None
        super().mouseReleaseEvent(event)


def _ensure_stdio() -> None:
    """Pastikan stdout/stderr aman saat dijalankan dari launcher tanpa terminal/TTY."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _notify_existing_instance(server_name: str) -> bool:
    """Jika instance sudah berjalan, kirim sinyal tampilkan panel dan kembalikan True."""
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if sock.waitForConnected(200):
        sock.write(b"SHOW\n")
        sock.flush()
        sock.waitForBytesWritten(200)
        sock.disconnectFromServer()
        return True
    return False


def main():
    _ensure_stdio()

    parser = argparse.ArgumentParser(description="Floating PyQt6 Voice Mentor")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    parser.add_argument(
        "--input-device",
        type=str,
        default=None,
        help="Indeks atau potongan nama device mikrofon (case-insensitive, mis. 'Mic1')",
    )
    parser.add_argument(
        "--half-duplex",
        action="store_true",
        help="Bisukan pengiriman audio mic saat speaker sedang memutar untuk mencegah echo",
    )
    parser.add_argument(
        "--no-noise",
        action="store_true",
        help="Tekan pesan stderr ALSA/JACK saat mengakses perangkat audio",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Catat event interrupted, turn_complete, dan ukuran antrean output ke ~/.cache/voice-mentor.log",
    )
    args = parser.parse_args()

    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    app = QApplication(sys.argv)
    app.setApplicationName("voice-mentor")
    app.setDesktopFileName("voice-mentor")
    mascot_icon = build_mascot_icon()
    app.setWindowIcon(mascot_icon)

    server_name = f"voice-mentor-{os.getuid()}"
    if _notify_existing_instance(server_name):
        sys.exit(0)

    QLocalServer.removeServer(server_name)
    ipc_server = QLocalServer(app)
    ipc_server.listen(server_name)

    saved_half_duplex = bool(_load_settings().get("half_duplex", False))
    effective_half_duplex = True if args.half_duplex else saved_half_duplex

    bridge = MentorBridge()
    worker = LiveSessionWorker(
        model=args.model,
        bridge=bridge,
        input_device_spec=args.input_device,
        half_duplex=effective_half_duplex,
        no_noise=args.no_noise,
        debug=args.debug,
    )
    win = FloatingMentorWindow(worker=worker, bridge=bridge)
    win.setWindowIcon(mascot_icon)

    def _on_ipc_connection():
        while ipc_server.hasPendingConnections():
            conn = ipc_server.nextPendingConnection()
            if conn is None:
                continue
            conn.waitForReadyRead(100)
            payload = bytes(conn.readAll()).decode("utf-8", errors="ignore").strip()
            conn.close()
            if payload == "SHOW":
                win.show_panel()

    ipc_server.newConnection.connect(_on_ipc_connection)

    tray_icon = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray_icon = QSystemTrayIcon(mascot_icon, app)
        tray_icon.setToolTip("Banking Repo Mentor")
        tray_menu = QMenu()
        tray_menu.setStyleSheet(_dark_menu_style())
        tray_open = tray_menu.addAction("Buka")
        tray_quit = tray_menu.addAction("Keluar")
        tray_open.triggered.connect(win.show_panel)
        tray_quit.triggered.connect(app.quit)
        tray_icon.setContextMenu(tray_menu)
        tray_icon.activated.connect(
            lambda reason: win.show_panel()
            if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick)
            else None
        )
        tray_icon.show()

    screen = app.primaryScreen().availableGeometry()
    win.move(screen.right() - win.width() - 20, screen.top() + 50)
    win.show()

    # Pastikan Ctrl+C (SIGINT) dan SIGTERM menghentikan aplikasi dengan bersih
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, lambda *_args: QTimer.singleShot(0, app.quit))
    sig_wakeup_timer = QTimer(app)
    sig_wakeup_timer.setInterval(1000)
    sig_wakeup_timer.timeout.connect(lambda: None)
    sig_wakeup_timer.start()

    def _cleanup():
        if tray_icon is not None:
            tray_icon.hide()
        ipc_server.close()
        worker.stop()

    app.aboutToQuit.connect(_cleanup)
    worker.start()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
