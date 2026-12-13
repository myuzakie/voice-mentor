"""Deterministik fake Gemini Live API + PyAudio untuk benchmark offline."""

import asyncio
from dataclasses import dataclass, field
import math
import struct
import time
from typing import Any


def _make_sine_pcm16(sample_rate: int, duration_ms: int, freq_hz: float = 440.0) -> bytes:
    """Buat buffer PCM 16-bit mono sintetis."""
    n_samples = int(sample_rate * duration_ms / 1000)
    out = bytearray(n_samples * 2)
    amp = 6000
    for i in range(n_samples):
        val = int(amp * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        struct.pack_into("<h", out, i * 2, val)
    return bytes(out)


SYNTHETIC_24K_CHUNK = _make_sine_pcm16(24000, 40)  # 40ms @ 24kHz = 1920 bytes


@dataclass
class FakeInlineData:
    data: bytes
    mime_type: str = "audio/pcm;rate=24000"


@dataclass
class FakePart:
    inline_data: FakeInlineData | None = None
    text: str | None = None


@dataclass
class FakeModelTurn:
    parts: list[FakePart] = field(default_factory=list)


@dataclass
class FakeTranscription:
    text: str


@dataclass
class FakeServerContent:
    model_turn: FakeModelTurn | None = None
    output_transcription: FakeTranscription | None = None
    input_transcription: FakeTranscription | None = None
    turn_complete: bool = False
    interrupted: bool = False


@dataclass
class FakeFunctionCall:
    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class FakeToolCall:
    function_calls: list[FakeFunctionCall] = field(default_factory=list)


@dataclass
class FakeResponse:
    tool_call: FakeToolCall | None = None
    server_content: FakeServerContent | None = None


class BenchMetricsTracker:
    """Mengumpulkan latensi input->audio pertama dan underrun speaker."""

    def __init__(self) -> None:
        self.audio_chunks_sent = 0
        self.text_inputs_sent = 0
        self.turns_completed = 0
        self.tool_calls_completed = 0
        self.latencies_ms: list[float] = []
        self.speaker_underruns = 0

        self._turn_input_ts: float | None = None
        self._awaiting_first_audio = False
        self._turn_audio_active = False
        self._last_write_end_ts: float | None = None

    def mark_input_sent(self) -> None:
        self._turn_input_ts = time.perf_counter()
        self._awaiting_first_audio = True

    def mark_turn_started(self) -> None:
        self._turn_audio_active = True
        self._last_write_end_ts = None

    def mark_turn_ended(self) -> None:
        self._turn_audio_active = False
        self._last_write_end_ts = None
        self.turns_completed += 1

    def record_speaker_write(self, nbytes: int, sample_rate: int) -> float:
        now = time.perf_counter()
        if self._awaiting_first_audio and self._turn_input_ts is not None:
            self.latencies_ms.append((now - self._turn_input_ts) * 1000.0)
            self._awaiting_first_audio = False

        if self._turn_audio_active and self._last_write_end_ts is not None:
            gap = now - self._last_write_end_ts
            if gap > 0.060:  # > 60ms gap di tengah giliran = underrun
                self.speaker_underruns += 1

        duration = nbytes / (2.0 * sample_rate)
        self._last_write_end_ts = now + duration
        return duration


class FakeLiveSession:
    """Sesi Gemini Live palsu yang deterministik dan tanpa jaringan."""

    def __init__(
        self,
        tracker: BenchMetricsTracker,
        reply_every_n_audio_chunks: int = 0,
        chunks_per_turn: int = 10,
        chunk_interval_s: float = 0.035,
        ready_event: asyncio.Event | None = None,
    ) -> None:
        self.tracker = tracker
        self.reply_every_n_audio_chunks = reply_every_n_audio_chunks
        self.chunks_per_turn = chunks_per_turn
        self.chunk_interval_s = chunk_interval_s
        self._ready_event = ready_event

        self._incoming_turns: asyncio.Queue[str] = asyncio.Queue()
        self._tool_done_event: asyncio.Event = asyncio.Event()
        self._closed = False
        self._audio_since_reply = 0
        self._turn_seq = 0

    async def send_realtime_input(self, *, audio=None, text=None, **_kwargs) -> None:
        if text is not None:
            self.tracker.text_inputs_sent += 1
            self.tracker.mark_input_sent()
            await self._incoming_turns.put(str(text))
            return
        if audio is not None:
            self.tracker.audio_chunks_sent += 1
            if self.reply_every_n_audio_chunks > 0:
                self._audio_since_reply += 1
                if self._audio_since_reply >= self.reply_every_n_audio_chunks:
                    self._audio_since_reply = 0
                    self.tracker.mark_input_sent()
                    await self._incoming_turns.put("voice-turn")

    async def send_client_content(self, **_kwargs) -> None:
        self.tracker.text_inputs_sent += 1
        self.tracker.mark_input_sent()
        await self._incoming_turns.put("client-content")

    async def send_tool_response(self, *, function_responses=None, **_kwargs) -> None:
        if function_responses:
            self.tracker.tool_calls_completed += len(function_responses)
        self._tool_done_event.set()

    async def receive(self):
        if self._ready_event is not None and not self._ready_event.is_set():
            self._ready_event.set()
        while not self._closed:
            prompt = await self._incoming_turns.get()
            self._turn_seq += 1
            self.tracker.mark_turn_started()

            # 1. Kirim satu tool_call read_repo_file (pada giliran ganjil atau tiap giliran)
            self._tool_done_event.clear()
            yield FakeResponse(
                tool_call=FakeToolCall(
                    function_calls=[
                        FakeFunctionCall(
                            id=f"fc-{self._turn_seq}",
                            name="read_repo_file",
                            args={"relative_path": "README.md", "max_chars": 800},
                        )
                    ]
                )
            )
            await self._tool_done_event.wait()

            # 2. Kirim audio 24kHz berkala + transkripsi
            words = [
                "Oke, ",
                f"ini jawaban giliran {self._turn_seq} ",
                f"untuk {prompt}. ",
                "Struktur service sudah terbaca.",
            ]
            for idx in range(self.chunks_per_turn):
                if self._closed:
                    return
                txt = words[idx] if idx < len(words) else None
                sc = FakeServerContent(
                    model_turn=FakeModelTurn(
                        parts=[FakePart(inline_data=FakeInlineData(data=SYNTHETIC_24K_CHUNK))]
                    ),
                    output_transcription=FakeTranscription(text=txt) if txt else None,
                )
                yield FakeResponse(server_content=sc)
                await asyncio.sleep(self.chunk_interval_s)

            # 3. Turn complete
            self.tracker.mark_turn_ended()
            yield FakeResponse(server_content=FakeServerContent(turn_complete=True))

    async def close(self) -> None:
        self._closed = True
        self._tool_done_event.set()


class _FakeConnectCM:
    def __init__(self, session: FakeLiveSession) -> None:
        self._session = session

    async def __aenter__(self) -> FakeLiveSession:
        return self._session

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        await self._session.close()


class _FakeLiveNamespace:
    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def connect(self, **_kwargs) -> _FakeConnectCM:
        return _FakeConnectCM(self._session_factory())


class _FakeAioNamespace:
    def __init__(self, session_factory) -> None:
        self.live = _FakeLiveNamespace(session_factory)


class FakeGenAIClient:
    def __init__(self, session_factory, **_kwargs) -> None:
        self.aio = _FakeAioNamespace(session_factory)


class FakeInputStream:
    def __init__(self, rate: int, frames_per_buffer: int) -> None:
        self.rate = rate
        self.frames_per_buffer = frames_per_buffer
        self._closed = False
        self._chunk = b"\x20\x00" * frames_per_buffer

    def read(self, num_frames: int, exception_on_overflow: bool = False) -> bytes:
        if self._closed:
            return b""
        time.sleep(num_frames / float(self.rate))
        if num_frames == self.frames_per_buffer:
            return self._chunk
        return b"\x20\x00" * num_frames

    def stop_stream(self) -> None:
        pass

    def close(self) -> None:
        self._closed = True


class FakeOutputStream:
    def __init__(self, rate: int, tracker: BenchMetricsTracker) -> None:
        self.rate = rate
        self.tracker = tracker
        self._closed = False

    def write(self, data: bytes) -> None:
        if self._closed or not data:
            return
        dur = self.tracker.record_speaker_write(len(data), self.rate)
        time.sleep(dur)

    def stop_stream(self) -> None:
        pass

    def start_stream(self) -> None:
        pass

    def close(self) -> None:
        self._closed = True


class FakePyAudio:
    def __init__(self, tracker: BenchMetricsTracker) -> None:
        self.tracker = tracker

    def get_device_count(self) -> int:
        return 1

    def get_device_info_by_index(self, index: int) -> dict[str, Any]:
        return {
            "index": index,
            "name": "Fake Benchmark Mic",
            "maxInputChannels": 1,
            "maxOutputChannels": 1,
            "defaultSampleRate": 16000.0,
        }

    def get_default_input_device_info(self) -> dict[str, Any]:
        return self.get_device_info_by_index(0)

    def open(self, *, rate: int = 16000, input: bool = False, output: bool = False, frames_per_buffer: int = 1024, **_kwargs):
        if input:
            return FakeInputStream(rate=rate, frames_per_buffer=frames_per_buffer)
        return FakeOutputStream(rate=rate, tracker=self.tracker)

    def terminate(self) -> None:
        pass
