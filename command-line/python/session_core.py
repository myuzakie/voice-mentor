"""Core Gemini Live session backend (headless, no PyQt6 import)."""

import argparse
import array
import asyncio
from dataclasses import dataclass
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
from typing import Callable

import pyaudio

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ide_bridge  # noqa: E402
import tools  # noqa: E402

DEFAULT_MODEL = tools.MODEL

FORMAT = pyaudio.paInt16
CHANNELS = 1
SEND_SAMPLE_RATE = 16000
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE = 1024

HALF_DUPLEX_TAIL_MS = 600
# Delay between reconnect attempts; give up when exhausted. A session lasting RECONNECT_STABLE_S resets the count.
RECONNECT_DELAYS = (1, 2, 4, 8, 16)
RECONNECT_STABLE_S = 30.0
# Hard cap against retry storms: tool calls executed per turn (reset on turn_complete/interrupted).
MAX_TOOL_CALLS_PER_TURN = 6
BARGE_IN_GATE_ENABLED = True
BARGE_IN_LEVEL_THRESHOLD = 0.08
PLAYBACK_FRAMES_PER_BUFFER = 2048
JITTER_BUFFER_MS = 150
JITTER_BUFFER_BYTES = int(RECEIVE_SAMPLE_RATE * 2 * JITTER_BUFFER_MS / 1000)
DEBUG_LOG_PATH = Path.home() / ".cache" / "voice-mentor.log"
SETTINGS_PATH = Path.home() / ".config" / "voice-mentor" / "settings.json"

_SPEAKER_STOP = object()
_SPEAKER_FLUSH = object()
_SPEAKER_TURN_DONE = object()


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
    """Resample a 16-bit mono PCM buffer from src_rate to dst_rate with linear interpolation."""
    if src_rate == dst_rate or src_rate <= 0 or dst_rate <= 0 or len(data) < 2:
        return data
    samples = array.array("h")
    samples.frombytes(data[: len(data) - (len(data) % 2)])
    n_in = len(samples)
    if n_in < 2:
        return data
    n_out = max(1, int(round(n_in * dst_rate / src_rate)))
    if src_rate % dst_rate == 0:  # 48k/32k -> 16k: take every k-th sample, no Python loop
        return samples[:: src_rate // dst_rate][:n_out].tobytes()
    # shortcut: per-sample loop for fractional ratios (44.1k); vectorize if it shows up in the bench.
    ratio = (n_in - 1) / max(1, n_out - 1)
    last = n_in - 1
    out = array.array("h")
    append = out.append
    for i in range(n_out):
        pos = i * ratio
        idx = int(pos)
        a = samples[idx]
        # Interpolating two int16 samples never leaves the range, so no clamp.
        append(round(a + (samples[idx + 1] - a) * (pos - idx)) if idx < last else a)
    return out.tobytes()


def _compute_pcm16_level(data: bytes) -> float:
    """Compute the normalized RMS level (0.0 - 1.0) of a signed 16-bit PCM buffer."""
    if len(data) < 2:
        return 0.0
    samples = memoryview(data[: len(data) - (len(data) % 2)]).cast("h")
    if not samples:
        return 0.0
    rms = math.sqrt(math.sumprod(samples, samples) / len(samples))
    return min(1.0, rms / 8000.0)


@dataclass
class SessionCallbacks:
    on_status: Callable[[str], None] | None = None
    on_error: Callable[[str], None] | None = None
    on_bubble: Callable[[str, str], None] | None = None
    on_mentor_delta: Callable[[str], None] | None = None
    on_mic_state: Callable[[bool], None] | None = None
    on_mic_level: Callable[[float, float], None] | None = None
    on_typing: Callable[[bool], None] | None = None
    on_input_transcript: Callable[[str, bool], None] | None = None  # (text, interim)
    on_speaking: Callable[[bool], None] | None = None


class LiveSessionCore:
    """Run a Gemini Live API session on a background asyncio loop without PyQt6."""

    def __init__(
        self,
        model: str,
        callbacks: SessionCallbacks | None = None,
        input_device_spec: str | None = None,
        half_duplex: bool = False,
        no_noise: bool = False,
        debug: bool = False,
    ):
        self.model = model
        self.callbacks = callbacks or SessionCallbacks()
        self.input_device_spec = input_device_spec
        self.half_duplex = half_duplex
        self.no_noise = no_noise
        self.debug = debug

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._mic_enabled = False
        self._playing = False
        self._drop_turn_audio = False  # stop_speaking(): drop the rest of this turn's audio
        self._turn_open = False  # a model turn has not reached turn_complete yet
        self._half_duplex_hold_until = 0.0
        self._mic_peak = 0.0
        self._requested_device_index: int | None = None
        self.active_device_index: int | None = None
        self.active_device_name: str | None = None
        self._session = None
        self._connected_at: float | None = None
        self._resume_handle: str | None = None
        self._speaker_queue: queue.Queue[object] = queue.Queue()
        self._speaker_thread: threading.Thread | None = None
        self._mic_stream_lock = threading.Lock()
        self._mic_wake_event: asyncio.Event | None = None
        self._reset_mentor_bubble = False
        self._pya: pyaudio.PyAudio | None = None
        self.used_force_exit = False
        self.last_mic_open_ms = 0.0

    def _notify_mic_loop(self) -> None:
        loop = self._loop
        evt = self._mic_wake_event
        if loop is not None and evt is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                pass

    @property
    def _is_playing_audio(self) -> bool:
        return self._playing

    @_is_playing_audio.setter
    def _is_playing_audio(self, value: bool) -> None:
        if value != self._playing:  # emit only on change; the setter runs for every chunk in the speaker thread
            self._playing = value
            self._emit("on_speaking", value)

    def _emit(self, name: str, *args) -> None:
        cb = getattr(self.callbacks, name, None)
        if cb is not None:
            cb(*args)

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

    def _flush_speaker_queue(self) -> None:
        """Drop queued audio and ask the speaker thread to flush its stream (STOP is preserved)."""
        while not self._speaker_queue.empty():
            try:
                item = self._speaker_queue.get_nowait()
                if item is _SPEAKER_STOP:
                    self._speaker_queue.put_nowait(_SPEAKER_STOP)
                    break
            except queue.Empty:
                break
        self._speaker_queue.put_nowait(_SPEAKER_FLUSH)

    def stop_speaking(self) -> None:
        """Cut the tutor's voice now. shortcut: the server still finishes the turn; the remaining audio is dropped
        until turn_complete/interrupted. Upgrade when the Live API lets the client cancel generation."""
        self._drop_turn_audio = self._turn_open  # the turn is already over -> do not mute the next one
        self._flush_speaker_queue()

    def set_half_duplex(self, enabled: bool) -> None:
        self.half_duplex = enabled
        self._half_duplex_hold_until = 0.0
        _save_settings({"half_duplex": enabled})

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_thread, daemon=True)
        self._thread.start()

    def stop(self, allow_force_exit: bool = True):
        self._mic_enabled = False
        self._mic_peak = 0.0
        self._emit("on_mic_level", 0.0, 0.0)
        self._stop_event.set()
        self._notify_mic_loop()
        self._speaker_queue.put_nowait(_SPEAKER_STOP)
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_all_tasks)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._speaker_thread and self._speaker_thread.is_alive():
            self._speaker_thread.join(timeout=2.0)
        self._terminate_pya()
        if (self._thread and self._thread.is_alive()) or (
            self._speaker_thread and self._speaker_thread.is_alive()
        ):
            self.used_force_exit = True
            if allow_force_exit:
                os._exit(0)

    def _locked_read(self, stream) -> bytes:
        with self._mic_stream_lock:
            return stream.read(CHUNK_SIZE, exception_on_overflow=False)

    def _terminate_pya(self):
        # Terminating while the speaker is still writing to the stream = PortAudio segfault; leaking is better.
        if self._speaker_thread is not None and self._speaker_thread.is_alive():
            return
        if self._pya is not None:
            try:
                with tools.suppress_audio_stderr(self.no_noise):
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
        self._emit("on_mic_state", enabled)
        if not enabled:
            self._mic_peak = 0.0
            self._emit("on_mic_level", 0.0, 0.0)
        self._notify_mic_loop()

    def list_input_devices(self) -> list[tuple[int, str]]:
        """Return the list of (index, name) for all input devices (maxInputChannels > 0)."""
        pya = self._pya
        temp_pya = None
        if pya is None:
            with tools.suppress_audio_stderr(self.no_noise):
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
                    with tools.suppress_audio_stderr(self.no_noise):
                        temp_pya.terminate()
                except Exception:
                    pass

    def _resolve_input_device(self) -> int | None:
        assert self._pya is not None
        devices = self.list_input_devices()
        if not devices:
            self._emit("on_error", "No microphone input device detected.")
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
            self._emit(
                "on_error",
                f"Input device '{spec}' not found.\nAvailable input devices:\n{avail}",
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
        self._notify_mic_loop()

    def send_text_message(self, text: str):
        text = text.strip()
        if not text:
            return
        if not self._loop or not self._session:
            self._emit(
                "on_error",
                "Not connected to a Gemini Live session. Click Reconnect first.",
            )
            return
        self._reset_mentor_bubble = True
        self._emit("on_bubble", "user", text)
        self._emit("on_typing", True)
        asyncio.run_coroutine_threadsafe(
            self._session.send_realtime_input(text=text),
            self._loop,
        )

    def _run_thread(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            with tools.suppress_audio_stderr(self.no_noise):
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
            self._emit("on_error", full_err)
            self._emit(
                "on_bubble",
                "tool",
                f"Connection/session error:\n{traceback.format_exc().strip()}",
            )
        finally:
            self._terminate_pya()
            try:
                self._loop.close()
            except Exception:
                pass
            self._loop = None
            self._emit("on_status", "Disconnected")

    async def _main_async(self):
        if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            self._emit(
                "on_error",
                "GEMINI_API_KEY is not set. Add GEMINI_API_KEY to ~/.config/voice-mentor/env, then click Reconnect.",
            )
            return

        from google import genai  # lazy: ~270 ms, not needed to show the GUI

        client = genai.Client(http_options={"api_version": "v1beta"})
        config = tools.build_config()
        self._mic_wake_event = asyncio.Event()
        self._resume_handle = None
        attempt = 0
        ever_connected = False

        self._emit("on_error", "")
        while not self._stop_event.is_set():
            self._emit("on_status", "Reconnecting..." if ever_connected else "Connecting...")
            config["session_resumption"] = {"handle": self._resume_handle}
            self._connected_at = None
            try:
                await self._run_session(client, config)
                return
            except Exception as exc:
                connected_at = self._connected_at
                ever_connected = ever_connected or connected_at is not None
                # A failure from the very start (wrong key/model) is not retried.
                if not ever_connected or self._stop_event.is_set():
                    raise
                if connected_at is None:
                    self._resume_handle = None  # handle rejected by the server -> new session
                elif time.monotonic() - connected_at >= RECONNECT_STABLE_S:
                    attempt = 0
                if attempt >= len(RECONNECT_DELAYS):
                    raise
                delay = RECONNECT_DELAYS[attempt]
                attempt += 1
                self._debug_log(f"event=reconnect attempt={attempt} error={type(exc).__name__}: {exc}")
                self._turn_open = self._drop_turn_audio = False
                self._emit("on_typing", False)
                self._emit(
                    "on_error",
                    f"Connection lost ({type(exc).__name__}). Reconnecting in {delay} s...",
                )
                await asyncio.sleep(delay)

    async def _run_session(self, client, config: dict) -> None:
        while not self._speaker_queue.empty():
            try:
                self._speaker_queue.get_nowait()
            except queue.Empty:
                break
        async with client.aio.live.connect(model=self.model, config=config) as session:
            self._session = session
            self._connected_at = time.monotonic()
            self._emit("on_error", "")
            self._emit("on_status", "Connected")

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
                # Wait for the old loops to really finish before the next session opens.
                await asyncio.gather(*tasks, return_exceptions=True)
                self._session = None
                self._speaker_queue.put_nowait(_SPEAKER_STOP)
                if self._speaker_thread and self._speaker_thread.is_alive():
                    self._speaker_thread.join(timeout=1.5)
                self._speaker_thread = None

    async def _mic_loop(self, session):
        assert self._pya is not None
        assert self._mic_wake_event is not None

        # Resolve the device at startup so --input-device errors show immediately
        self._resolve_input_device()

        while not self._stop_event.is_set():
            if not self._mic_enabled:
                self._mic_wake_event.clear()
                if not self._mic_enabled and not self._stop_event.is_set():
                    await self._mic_wake_event.wait()
                continue

            dev_idx = self._resolve_input_device()
            if dev_idx is None:
                self._mic_wake_event.clear()
                if not self._stop_event.is_set():
                    await self._mic_wake_event.wait()
                continue

            stream = None
            stream_rate = SEND_SAMPLE_RATE
            t_open = time.perf_counter()

            def _open_input_checked(rate_val: int):
                assert self._pya is not None
                with tools.suppress_audio_stderr(self.no_noise):
                    st = self._pya.open(
                        format=FORMAT,
                        channels=CHANNELS,
                        rate=rate_val,
                        input=True,
                        input_device_index=dev_idx,
                        frames_per_buffer=CHUNK_SIZE,
                    )
                if self._stop_event.is_set() or not self._mic_enabled:
                    try:
                        st.stop_stream()
                        st.close()
                    except Exception:
                        pass
                    return None
                return st

            try:
                try:
                    stream = await asyncio.to_thread(_open_input_checked, SEND_SAMPLE_RATE)
                except Exception:
                    if self._stop_event.is_set():
                        break
                    dev_info = self._pya.get_device_info_by_index(dev_idx)
                    stream_rate = max(
                        8000,
                        int(round(float(dev_info.get("defaultSampleRate", SEND_SAMPLE_RATE)))),
                    )
                    stream = await asyncio.to_thread(_open_input_checked, stream_rate)
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                self._emit(
                    "on_error",
                    f"Failed to open the microphone stream ({self.active_device_name or dev_idx}): {exc}",
                )
                self._mic_wake_event.clear()
                if not self._stop_event.is_set():
                    await self._mic_wake_event.wait()
                continue

            if stream is None:
                continue

            self.last_mic_open_ms = (time.perf_counter() - t_open) * 1000.0
            self._debug_log(f"event=mic_opened device={dev_idx} open_ms={self.last_mic_open_ms:.1f}")

            try:
                while (
                    self._mic_enabled
                    and not self._stop_event.is_set()
                    and self._requested_device_index == dev_idx
                ):
                    data = await asyncio.to_thread(self._locked_read, stream)
                    if not self._mic_enabled:
                        break

                    output_active = self._is_playing_audio or not self._speaker_queue.empty()
                    if self.half_duplex:
                        if output_active or time.monotonic() < self._half_duplex_hold_until:
                            self._mic_peak *= 0.85
                            self._emit("on_mic_level", 0.0, self._mic_peak)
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
                        self._emit("on_mic_level", 0.0, self._mic_peak)
                        continue

                    self._mic_peak = max(level, self._mic_peak * 0.92)
                    self._emit("on_mic_level", level, self._mic_peak)
                    await session.send_realtime_input(
                        audio={"data": send_data, "mime_type": "audio/pcm"}
                    )
            finally:
                with self._mic_stream_lock:  # wait for the in-flight read to finish
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                self._mic_peak = 0.0
                self._emit("on_mic_level", 0.0, 0.0)

    async def _receive_loop(self, session):
        from google.genai import types

        started_mentor_bubble = False
        marked_interrupted = False
        tool_calls_in_turn = 0

        while not self._stop_event.is_set():
            async for response in session.receive():
                if self._reset_mentor_bubble:
                    started_mentor_bubble = False
                    marked_interrupted = False
                    self._reset_mentor_bubble = False

                update = getattr(response, "session_resumption_update", None)
                if update and update.resumable and update.new_handle:
                    self._resume_handle = update.new_handle

                tool_call = getattr(response, "tool_call", None)
                if tool_call and getattr(tool_call, "function_calls", None):
                    self._emit("on_typing", True)
                    await asyncio.to_thread(
                        ide_bridge.send_overlay, {"type": "status", "state": "working"}
                    )
                    fn_responses = []
                    for fc in tool_call.function_calls:
                        args = dict(fc.args or {})
                        self._emit("on_bubble", "tool", f"{fc.name}({args})")
                        fn = tools.TOOL_MAP.get(fc.name)
                        if tool_calls_in_turn >= MAX_TOOL_CALLS_PER_TURN:
                            res = {
                                "error": f"Limit of {MAX_TOOL_CALLS_PER_TURN} tool calls per turn reached. "
                                "Answer with the information you already have."
                            }
                        elif fn is None:
                            tool_calls_in_turn += 1
                            res = {"error": f"Unknown tool '{fc.name}'."}
                        else:
                            tool_calls_in_turn += 1
                            try:
                                res = await asyncio.to_thread(fn, **args)
                            except Exception as exc:
                                res = {"error": f"Failed to run {fc.name}: {exc}"}
                        fn_responses.append(
                            types.FunctionResponse(
                                id=fc.id,
                                name=fc.name,
                                response={"result": res},
                            )
                        )
                    await session.send_tool_response(function_responses=fn_responses)
                    await asyncio.to_thread(
                        ide_bridge.send_overlay, {"type": "status", "state": "listening"}
                    )

                sc = getattr(response, "server_content", None)
                if not sc:
                    continue

                if getattr(sc, "interrupted", False):
                    tool_calls_in_turn = 0
                    qsize = self._speaker_queue.qsize()
                    self._debug_log(f"event=interrupted output_queue_size={qsize}")
                    self._drop_turn_audio = False
                    self._turn_open = False
                    self._flush_speaker_queue()
                    if started_mentor_bubble and not marked_interrupted:
                        self._emit("on_mentor_delta", " …")
                        marked_interrupted = True
                    self._emit("on_typing", False)

                if sc.model_turn:
                    self._turn_open = True
                    for part in sc.model_turn.parts:
                        if (
                            part.inline_data
                            and isinstance(part.inline_data.data, bytes)
                            and not self._drop_turn_audio
                        ):
                            self._speaker_queue.put_nowait(part.inline_data.data)

                for attr, interim in (("input_transcription", False), ("interim_input_transcription", True)):
                    tr = getattr(sc, attr, None)
                    if tr and getattr(tr, "text", None):
                        self._emit("on_input_transcript", tr.text, interim)

                if sc.output_transcription and sc.output_transcription.text:
                    txt = sc.output_transcription.text
                    self._emit("on_typing", False)
                    if not started_mentor_bubble:
                        self._emit("on_bubble", "mentor", "")
                        started_mentor_bubble = True
                        marked_interrupted = False
                    self._emit("on_mentor_delta", txt)

                if sc.turn_complete:
                    tool_calls_in_turn = 0
                    self._drop_turn_audio = False
                    self._turn_open = False
                    qsize = self._speaker_queue.qsize()
                    self._debug_log(f"event=turn_complete output_queue_size={qsize}")
                    self._speaker_queue.put_nowait(_SPEAKER_TURN_DONE)
                    started_mentor_bubble = False
                    marked_interrupted = False
                    self._emit("on_typing", False)

    def _speaker_thread_fn(self):
        assert self._pya is not None
        with tools.suppress_audio_stderr(self.no_noise):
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
            while not self._stop_event.is_set():
                if not primed and not pre_roll:
                    # Pure blocking while idle: zero polling, woken by a sentinel or audio
                    item = self._speaker_queue.get()
                elif pre_roll and not primed:
                    rem = max(
                        0.005,
                        (JITTER_BUFFER_MS / 1000.0) - (time.monotonic() - first_chunk_at),
                    )
                    try:
                        item = self._speaker_queue.get(timeout=rem)
                    except queue.Empty:
                        primed = True
                        self._is_playing_audio = True
                        stream.write(bytes(pre_roll))
                        pre_roll.clear()
                        continue
                else:
                    try:
                        item = self._speaker_queue.get(timeout=0.05)
                    except queue.Empty:
                        self._is_playing_audio = False
                        primed = False
                        self._half_duplex_hold_until = time.monotonic() + (
                            HALF_DUPLEX_TAIL_MS / 1000.0
                        )
                        continue

                if item is _SPEAKER_STOP:
                    break

                if item is _SPEAKER_FLUSH:
                    pre_roll.clear()
                    primed = False
                    self._is_playing_audio = False
                    self._half_duplex_hold_until = time.monotonic() + (
                        HALF_DUPLEX_TAIL_MS / 1000.0
                    )
                    try:
                        stream.stop_stream()
                        stream.start_stream()
                    except Exception:
                        pass
                    continue

                if item is _SPEAKER_TURN_DONE:
                    if pre_roll:
                        primed = True
                        self._is_playing_audio = True
                        stream.write(bytes(pre_roll))
                        pre_roll.clear()
                    if primed:
                        self._is_playing_audio = False
                        primed = False
                        self._half_duplex_hold_until = time.monotonic() + (
                            HALF_DUPLEX_TAIL_MS / 1000.0
                        )
                    continue

                assert isinstance(item, bytes)
                if not primed:
                    if not pre_roll:
                        first_chunk_at = time.monotonic()
                    pre_roll.extend(item)
                    if len(pre_roll) >= JITTER_BUFFER_BYTES or (
                        time.monotonic() - first_chunk_at
                    ) >= (JITTER_BUFFER_MS / 1000.0):
                        primed = True
                        self._is_playing_audio = True
                        stream.write(bytes(pre_roll))
                        pre_roll.clear()
                else:
                    buf = bytearray(item)
                    stop_pending = False
                    flush_pending = False
                    turn_done_pending = False
                    while not self._speaker_queue.empty():
                        try:
                            nxt = self._speaker_queue.get_nowait()
                        except queue.Empty:
                            break
                        if nxt is _SPEAKER_STOP:
                            stop_pending = True
                            break
                        if nxt is _SPEAKER_FLUSH:
                            flush_pending = True
                            break
                        if nxt is _SPEAKER_TURN_DONE:
                            turn_done_pending = True
                            break
                        if isinstance(nxt, bytes):
                            buf.extend(nxt)
                    if flush_pending:
                        pre_roll.clear()
                        primed = False
                        self._is_playing_audio = False
                        try:
                            stream.stop_stream()
                            stream.start_stream()
                        except Exception:
                            pass
                        continue
                    self._is_playing_audio = True
                    stream.write(bytes(buf))
                    if turn_done_pending:
                        self._is_playing_audio = False
                        primed = False
                        self._half_duplex_hold_until = time.monotonic() + (
                            HALF_DUPLEX_TAIL_MS / 1000.0
                        )
                    if stop_pending:
                        break
        finally:
            self._is_playing_audio = False
            self._half_duplex_hold_until = time.monotonic() + (
                HALF_DUPLEX_TAIL_MS / 1000.0
            )
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass


def shutdown(core: "LiveSessionCore", overlay_proc) -> None:
    """Teardown order: ignore signals -> stop core (streams closed, then pa.terminate) -> overlay."""
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)  # a repeated Ctrl+C must not interrupt cleanup
    try:
        core.stop()
    finally:
        ide_bridge.stop_overlay(overlay_proc)


def main(argv: list[str] | None = None, mic_on: bool = False) -> int:
    """CLI entrypoint without PyQt6. mic_on=True starts with the microphone enabled."""
    parser = argparse.ArgumentParser(description="Voice Mentor (CLI, no PyQt6)")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    parser.add_argument("--input-device", type=str, default=None)
    parser.add_argument("--half-duplex", action="store_true")
    parser.add_argument("--no-noise", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--mic-on", action="store_true", default=mic_on, help="Enable the microphone from the start")
    tools.add_repo_arg(parser)
    args = parser.parse_args(argv)
    tools.apply_repo_arg(parser, args.repo)

    stop_evt = threading.Event()
    signal.signal(signal.SIGINT, lambda *_a: stop_evt.set())
    signal.signal(signal.SIGTERM, lambda *_a: stop_evt.set())

    saved_hd = bool(_load_settings().get("half_duplex", False))
    hearing = False  # a [USER] line is being written

    def on_input_transcript(text: str, interim: bool) -> None:
        nonlocal hearing
        if interim:
            return
        if not hearing:
            print("\n[USER] ", end="")
            hearing = True
        print(text, end="", flush=True)

    def on_bubble(role: str, text: str) -> None:
        nonlocal hearing
        hearing = False
        if text:
            print(f"\n[{role.upper()}] {text}", flush=True)
        elif role == "mentor":
            print("\n[MENTOR] ", end="", flush=True)

    callbacks = SessionCallbacks(
        on_status=lambda s: print(f"[STATUS] {s}", flush=True),
        on_error=lambda e: print(f"[ERROR] {e}", file=sys.stderr, flush=True) if e else None,
        on_bubble=on_bubble,
        on_input_transcript=on_input_transcript,
        on_mentor_delta=lambda d: print(d, end="", flush=True),
    )
    core = LiveSessionCore(
        model=args.model,
        callbacks=callbacks,
        input_device_spec=args.input_device,
        half_duplex=True if args.half_duplex else saved_hd,
        no_noise=args.no_noise,
        debug=args.debug,
    )
    overlay_proc = ide_bridge.ensure_overlay()
    core.start()
    if args.mic_on:
        core.set_mic_enabled(True)
    try:
        while not stop_evt.is_set() and core.is_alive():
            stop_evt.wait(0.5)
    finally:
        shutdown(core, overlay_proc)
    print("\nConnection closed.")
    # The session died by itself (not Ctrl+C/SIGTERM) = failure: exit 1 so scripts/users know.
    return 0 if stop_evt.is_set() else 1


if __name__ == "__main__":
    sys.exit(main())
