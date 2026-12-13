"""Test regresi perilaku untuk session_core.py dan tools.py (tanpa PyQt6)."""

import asyncio
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

PYTHON_DIR = Path(__file__).resolve().parent
BENCH_DIR = PYTHON_DIR / "bench"
sys.path.insert(0, str(PYTHON_DIR))
sys.path.insert(0, str(BENCH_DIR))

import fake_live  # noqa: E402
import session_core  # noqa: E402
import tools  # noqa: E402


class _MultiDeviceFakePyAudio:
    def __init__(self, devices: list[dict], tracker: fake_live.BenchMetricsTracker):
        self._devices = devices
        self._tracker = tracker
        self.opened_input_indices: list[int] = []
        self.output_restarts = 0

    def get_device_count(self) -> int:
        return len(self._devices)

    def get_device_info_by_index(self, index: int) -> dict:
        return self._devices[index]

    def get_default_input_device_info(self) -> dict:
        return self._devices[0]

    def open(self, *, rate: int = 16000, input: bool = False, output: bool = False, input_device_index: int = 0, frames_per_buffer: int = 1024, **_kwargs):
        if input:
            self.opened_input_indices.append(input_device_index)
            return fake_live.FakeInputStream(rate=rate, frames_per_buffer=frames_per_buffer)
        stream = fake_live.FakeOutputStream(rate=rate, tracker=self._tracker)
        orig_stop = stream.stop_stream

        def _count_stop():
            self.output_restarts += 1
            orig_stop()

        stream.stop_stream = _count_stop
        return stream

    def terminate(self) -> None:
        pass


class _ScriptedLiveSession:
    """Sesi palsu yang mengirim daftar FakeResponse tertentu untuk uji regresi."""

    def __init__(self, responses: list[fake_live.FakeResponse]):
        self._responses = responses
        self.audio_sent: list[dict] = []
        self.tool_responses: list = []
        self._done = asyncio.Event()

    async def send_realtime_input(self, *, audio=None, text=None, **_kwargs):
        if audio is not None:
            self.audio_sent.append(audio)

    async def send_tool_response(self, *, function_responses=None, **_kwargs):
        self.tool_responses.append(function_responses)

    async def receive(self):
        for r in self._responses:
            yield r
            await asyncio.sleep(0.01)
        self._done.set()
        while True:
            await asyncio.sleep(1.0)


class SessionCoreRegressionTests(unittest.TestCase):
    def test_no_pyqt6_imported_by_core(self) -> None:
        self.assertNotIn("PyQt6", sys.modules)

    def test_clean_shutdown_without_force_exit(self) -> None:
        tracker = fake_live.BenchMetricsTracker()
        fake_pya = fake_live.FakePyAudio(tracker)
        ready = threading.Event()

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-fake"}),
            patch.object(
                session_core.genai,
                "Client",
                lambda **_kw: fake_live.FakeGenAIClient(
                    lambda: fake_live.FakeLiveSession(tracker=tracker)
                ),
            ),
            patch.object(session_core.pyaudio, "PyAudio", lambda: fake_pya),
        ):
            core = session_core.LiveSessionCore(
                model=session_core.DEFAULT_MODEL,
                callbacks=session_core.SessionCallbacks(
                    on_status=lambda s: ready.set() if s == "Connected" else None
                ),
                no_noise=True,
            )
            core.start()
            self.assertTrue(ready.wait(5.0))
            core.set_mic_enabled(True)
            time.sleep(0.12)
            core.set_mic_enabled(False)
            time.sleep(0.08)
            core.stop(allow_force_exit=False)

            self.assertFalse(core.used_force_exit)
            self.assertTrue(core._thread is None or not core._thread.is_alive())
            self.assertTrue(core._speaker_thread is None or not core._speaker_thread.is_alive())

    def test_interrupted_flushes_queue_and_preserves_single_bubble(self) -> None:
        bubbles: list[tuple[str, str]] = []
        deltas: list[str] = []
        responses = [
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(
                    model_turn=fake_live.FakeModelTurn(
                        parts=[fake_live.FakePart(inline_data=fake_live.FakeInlineData(data=b"\x01\x02" * 500))]
                    ),
                    output_transcription=fake_live.FakeTranscription(text="Bagian awal"),
                )
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(interrupted=True)
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(
                    output_transcription=fake_live.FakeTranscription(text=" sisa")
                )
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(turn_complete=True)
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(
                    output_transcription=fake_live.FakeTranscription(text="Giliran baru")
                )
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(turn_complete=True)
            ),
        ]
        scripted = _ScriptedLiveSession(responses)
        core = session_core.LiveSessionCore(
            model=session_core.DEFAULT_MODEL,
            callbacks=session_core.SessionCallbacks(
                on_bubble=lambda r, t: bubbles.append((r, t)),
                on_mentor_delta=lambda d: deltas.append(d),
            ),
            no_noise=True,
        )

        async def run_recv():
            task = asyncio.create_task(core._receive_loop(scripted))
            await asyncio.wait_for(scripted._done.wait(), timeout=2.0)
            core._stop_event.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(run_recv())

        # Hanya 2 bubble mentor: 1 sebelum turn_complete pertama (tidak pecah saat interrupted), 1 giliran baru
        mentor_bubbles = [b for b in bubbles if b[0] == "mentor"]
        self.assertEqual(len(mentor_bubbles), 2)
        self.assertEqual(deltas, ["Bagian awal", " …", " sisa", "Giliran baru"])
        # Queue harus berisi sentinel _SPEAKER_FLUSH (tidak ada audio tersisa sebelum flush)
        queued = []
        while not core._speaker_queue.empty():
            queued.append(core._speaker_queue.get_nowait())
        self.assertIn(session_core._SPEAKER_FLUSH, queued)
        self.assertIn(session_core._SPEAKER_TURN_DONE, queued)

    def test_transcription_event_ordering_with_tool_call(self) -> None:
        events: list[tuple] = []
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "README.md").write_text("# Banking Platform", encoding="utf-8")
            responses = [
                fake_live.FakeResponse(
                    tool_call=fake_live.FakeToolCall(
                        function_calls=[
                            fake_live.FakeFunctionCall(
                                id="tc-1",
                                name="read_repo_file",
                                args={"relative_path": "README.md"},
                            )
                        ]
                    )
                ),
                fake_live.FakeResponse(
                    server_content=fake_live.FakeServerContent(
                        output_transcription=fake_live.FakeTranscription(text="Halo ")
                    )
                ),
                fake_live.FakeResponse(
                    server_content=fake_live.FakeServerContent(
                        output_transcription=fake_live.FakeTranscription(text="dunia.")
                    )
                ),
                fake_live.FakeResponse(
                    server_content=fake_live.FakeServerContent(turn_complete=True)
                ),
            ]
            scripted = _ScriptedLiveSession(responses)
            core = session_core.LiveSessionCore(
                model=session_core.DEFAULT_MODEL,
                callbacks=session_core.SessionCallbacks(
                    on_bubble=lambda r, t: events.append(("bubble", r, t)),
                    on_mentor_delta=lambda d: events.append(("delta", d)),
                    on_typing=lambda a: events.append(("typing", a)),
                ),
                no_noise=True,
            )

            async def run_recv():
                with patch.object(tools, "REPO_ROOT", repo):
                    task = asyncio.create_task(core._receive_loop(scripted))
                    await asyncio.wait_for(scripted._done.wait(), timeout=2.0)
                    core._stop_event.set()
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

            asyncio.run(run_recv())

        self.assertEqual(len(scripted.tool_responses), 1)
        self.assertEqual(events[0], ("typing", True))
        self.assertEqual(events[1][0:2], ("bubble", "tool"))
        self.assertIn(("bubble", "mentor", ""), events)
        self.assertEqual([e[1] for e in events if e[0] == "delta"], ["Halo ", "dunia."])
        self.assertEqual(events[-1], ("typing", False))

    def test_half_duplex_gate_and_tail_blocks_mic(self) -> None:
        scripted = _ScriptedLiveSession([])
        tracker = fake_live.BenchMetricsTracker()
        fake_pya = fake_live.FakePyAudio(tracker)
        core = session_core.LiveSessionCore(
            model=session_core.DEFAULT_MODEL,
            half_duplex=True,
            no_noise=True,
        )
        core._pya = fake_pya
        core._mic_enabled = True

        async def scenario():
            core._mic_wake_event = asyncio.Event()
            # Simulasikan speaker aktif + tail 250ms
            core._is_playing_audio = True
            core._half_duplex_hold_until = time.monotonic() + 0.25
            task = asyncio.create_task(core._mic_loop(scripted))
            await asyncio.sleep(0.18)
            self.assertEqual(len(scripted.audio_sent), 0)

            # Matikan speaker dan biarkan tail habis -> audio mulai terkirim
            core._is_playing_audio = False
            core._half_duplex_hold_until = 0.0
            await asyncio.sleep(0.18)
            core._stop_event.set()
            core._notify_mic_loop()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            self.assertGreater(len(scripted.audio_sent), 0)

        asyncio.run(scenario())

    def test_mic_selection_substring_error_and_settings_persistence(self) -> None:
        tracker = fake_live.BenchMetricsTracker()
        devices = [
            {"index": 0, "name": "Built-in Audio Analog", "maxInputChannels": 1, "defaultSampleRate": 16000.0},
            {"index": 1, "name": "USB Headset Mic1", "maxInputChannels": 1, "defaultSampleRate": 48000.0},
            {"index": 2, "name": "HDMI Speaker Only", "maxInputChannels": 0, "defaultSampleRate": 48000.0},
        ]
        fake_pya = _MultiDeviceFakePyAudio(devices, tracker)

        with tempfile.TemporaryDirectory() as td:
            settings_path = Path(td) / "settings.json"
            with patch.object(session_core, "SETTINGS_PATH", settings_path):
                # 1. Substring case-insensitive
                errors: list[str] = []
                core = session_core.LiveSessionCore(
                    model=session_core.DEFAULT_MODEL,
                    callbacks=session_core.SessionCallbacks(on_error=errors.append),
                    input_device_spec="mic1",
                    no_noise=True,
                )
                core._pya = fake_pya
                self.assertEqual(core._resolve_input_device(), 1)
                self.assertEqual(core.active_device_name, "USB Headset Mic1")
                # Hanya device maxInputChannels > 0
                self.assertEqual(core.list_input_devices(), [(0, "Built-in Audio Analog"), (1, "USB Headset Mic1")])

                # 2. Switch mic menyimpan berdasarkan NAMA
                core.switch_input_device(1, "USB Headset Mic1")
                saved = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["input_device_name"], "USB Headset Mic1")

                # 3. Start berikutnya tanpa --input-device memakai nama tersimpan
                core2 = session_core.LiveSessionCore(model=session_core.DEFAULT_MODEL, no_noise=True)
                core2._pya = fake_pya
                self.assertEqual(core2._resolve_input_device(), 1)

                # 4. Device tidak ditemukan -> error jelas berisi daftar tersedia
                errs_missing: list[str] = []
                core3 = session_core.LiveSessionCore(
                    model=session_core.DEFAULT_MODEL,
                    callbacks=session_core.SessionCallbacks(on_error=errs_missing.append),
                    input_device_spec="TidakAdaMic",
                    no_noise=True,
                )
                core3._pya = fake_pya
                self.assertIsNone(core3._resolve_input_device())
                self.assertTrue(errs_missing)
                self.assertIn("USB Headset Mic1", errs_missing[-1])


if __name__ == "__main__":
    unittest.main()
