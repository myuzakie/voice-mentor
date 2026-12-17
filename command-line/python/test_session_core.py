"""Behavior regression tests for session_core.py and tools.py (no PyQt6)."""
# Test fakes deliberately replace attributes and methods.
# pyright: reportAttributeAccessIssue=false, reportIncompatibleMethodOverride=false

import array
import asyncio
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from google import genai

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
    """Fake session that sends a given list of FakeResponse for regression tests."""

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


class PcmHelperTests(unittest.TestCase):
    def test_level_silence_full_scale_and_odd_length(self) -> None:
        self.assertEqual(session_core._compute_pcm16_level(b""), 0.0)
        self.assertEqual(session_core._compute_pcm16_level(b"\x00\x00" * 64), 0.0)
        loud = array.array("h", [32767, -32768] * 32).tobytes()
        self.assertEqual(session_core._compute_pcm16_level(loud), 1.0)
        self.assertEqual(session_core._compute_pcm16_level(loud + b"\x01"), 1.0)

    def test_resample_length_range_and_identity(self) -> None:
        src = array.array("h", [-32768, 32767] * 300).tobytes()
        self.assertEqual(session_core._resample_pcm16(src, 16000, 16000), src)
        out = array.array("h")
        out.frombytes(session_core._resample_pcm16(src, 48000, 16000))
        self.assertEqual(len(out), 200)
        ramp = array.array("h", range(0, 3000, 3)).tobytes()  # 1000 linearly rising samples
        up = array.array("h")
        up.frombytes(session_core._resample_pcm16(ramp, 8000, 16000))
        self.assertEqual((up[0], up[-1]), (0, 2997))
        self.assertTrue(all(a <= b for a, b in zip(up, up[1:])))


class ToolCallCapTests(unittest.TestCase):
    def _fc_response(self, n: int, start: int = 0):
        return fake_live.FakeResponse(
            tool_call=fake_live.FakeToolCall(
                function_calls=[
                    fake_live.FakeFunctionCall(id=f"tc-{start + i}", name="dummy", args={})
                    for i in range(n)
                ]
            )
        )

    def _run(self, responses) -> tuple[list, list]:
        executed: list[int] = []
        scripted = _ScriptedLiveSession(responses)
        core = session_core.LiveSessionCore(model="m", no_noise=True)

        def dummy():
            executed.append(1)
            return {"ok": True}

        async def run_recv():
            with patch.dict(tools.TOOL_MAP, {"dummy": dummy}):
                task = asyncio.create_task(core._receive_loop(scripted))
                await asyncio.wait_for(scripted._done.wait(), timeout=2.0)
                core._stop_event.set()
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(run_recv())
        return executed, scripted.tool_responses

    def test_cap_per_turn_blocks_extra_calls_but_still_replies(self) -> None:
        cap = session_core.MAX_TOOL_CALLS_PER_TURN
        executed, replies = self._run([self._fc_response(cap + 4)])
        self.assertEqual(len(executed), cap)  # the rest are not executed
        flat = [fr for batch in replies for fr in batch]
        self.assertEqual(len(flat), cap + 4)  # every call still gets a reply so the model does not hang
        errors = [fr for fr in flat if "error" in fr.response["result"]]
        self.assertEqual(len(errors), 4)

    def test_cap_spans_multiple_tool_messages_and_resets_on_turn_complete(self) -> None:
        cap = session_core.MAX_TOOL_CALLS_PER_TURN
        turn_done = fake_live.FakeResponse(
            server_content=fake_live.FakeServerContent(turn_complete=True)
        )
        executed, _ = self._run(
            [self._fc_response(cap - 1), self._fc_response(3, 100), turn_done, self._fc_response(2, 200)]
        )
        self.assertEqual(len(executed), cap + 2)  # turn 1 capped, turn 2 starts from zero


class ReconnectTests(unittest.TestCase):
    """Dropped session -> reconnect with the resume handle; an initial failure is not retried."""

    def _run(self, plans: list[str]):
        """plans[i]: 'drop' (drops after getting a handle), 'fail' (connect fails), 'stay'."""
        tracker = fake_live.BenchMetricsTracker()
        handles: list = []
        statuses: list[str] = []
        stayed = threading.Event()

        class Session(fake_live.FakeLiveSession):
            def __init__(self, plan: str) -> None:
                super().__init__(tracker=tracker)
                self.plan = plan

            async def receive(self):
                if self.plan == "drop":
                    resp = fake_live.FakeResponse()
                    resp.session_resumption_update = types.SimpleNamespace(
                        resumable=True, new_handle="h1"
                    )
                    yield resp
                    raise ConnectionError("drop")
                stayed.set()
                await asyncio.Event().wait()

        class Client(fake_live.FakeGenAIClient):
            def __init__(self, **_kw) -> None:
                super().__init__(lambda: None)
                self.aio.live.connect = self._connect

            def _connect(self, *, config, **_kw):
                handles.append(config["session_resumption"]["handle"])
                plan = plans[min(len(handles), len(plans)) - 1]
                if plan == "fail":
                    raise ConnectionError("refused")
                return fake_live._FakeConnectCM(Session(plan))

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-fake"}),
            patch.object(genai, "Client", Client),
            patch.object(session_core.pyaudio, "PyAudio", lambda: fake_live.FakePyAudio(tracker)),
            patch.object(session_core, "RECONNECT_DELAYS", (0.01, 0.01)),
            patch.object(session_core.traceback, "print_exc", lambda: None),
        ):
            core = session_core.LiveSessionCore(
                model="m",
                callbacks=session_core.SessionCallbacks(on_status=statuses.append),
                no_noise=True,
            )
            core.start()
            deadline = time.monotonic() + 5
            while core.is_alive() and not stayed.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            alive = core.is_alive()
            core.stop(allow_force_exit=False)
        self.assertFalse(core.used_force_exit)
        return handles, statuses, alive

    def test_drop_reconnects_with_resume_handle(self) -> None:
        handles, statuses, alive = self._run(["drop", "stay"])
        self.assertTrue(alive)
        self.assertEqual(handles, [None, "h1"])
        self.assertIn("Reconnecting...", statuses)

    def test_rejected_handle_falls_back_to_new_session(self) -> None:
        handles, _, alive = self._run(["drop", "fail", "stay"])
        self.assertTrue(alive)
        self.assertEqual(handles, [None, "h1", None])

    def test_gives_up_after_all_delays(self) -> None:
        handles, statuses, alive = self._run(["drop", "fail"])
        self.assertFalse(alive)
        self.assertEqual(len(handles), 3)  # initial + 2 delays
        self.assertEqual(statuses[-1], "Disconnected")

    def test_initial_failure_is_not_retried(self) -> None:
        handles, _, alive = self._run(["fail"])
        self.assertFalse(alive)
        self.assertEqual(len(handles), 1)


class BacklogLimitTests(unittest.TestCase):
    def test_config_enables_context_compression(self) -> None:
        self.assertEqual(tools.build_config()["context_window_compression"], {"sliding_window": {}})

    def test_search_stops_at_file_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(3):
                Path(tmp, f"f{i}.txt").write_text("nothing\n")
            with patch.object(tools, "SEARCH_MAX_FILES", 2):
                res = tools._search_code_impl("zzz", repo_root=Path(tmp))
        self.assertTrue(res["truncated"])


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
                genai,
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
                    output_transcription=fake_live.FakeTranscription(text="First part"),
                )
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(interrupted=True)
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(
                    output_transcription=fake_live.FakeTranscription(text=" rest")
                )
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(turn_complete=True)
            ),
            fake_live.FakeResponse(
                server_content=fake_live.FakeServerContent(
                    output_transcription=fake_live.FakeTranscription(text="New turn")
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

        # Only 2 mentor bubbles: one before the first turn_complete (not split by interrupted), one new turn
        mentor_bubbles = [b for b in bubbles if b[0] == "mentor"]
        self.assertEqual(len(mentor_bubbles), 2)
        self.assertEqual(deltas, ["First part", " …", " rest", "New turn"])
        # The queue must hold the _SPEAKER_FLUSH sentinel (no audio left before the flush)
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
                        output_transcription=fake_live.FakeTranscription(text="world.")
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
        self.assertEqual([e[1] for e in events if e[0] == "delta"], ["Halo ", "world."])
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
            # Simulate an active speaker + 250 ms tail
            core._is_playing_audio = True
            core._half_duplex_hold_until = time.monotonic() + 0.25
            task = asyncio.create_task(core._mic_loop(scripted))
            await asyncio.sleep(0.18)
            self.assertEqual(len(scripted.audio_sent), 0)

            # Turn the speaker off and let the tail expire -> audio starts flowing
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
                # Only devices with maxInputChannels > 0
                self.assertEqual(core.list_input_devices(), [(0, "Built-in Audio Analog"), (1, "USB Headset Mic1")])

                # 2. Switch mic saves by NAME
                core.switch_input_device(1, "USB Headset Mic1")
                saved = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["input_device_name"], "USB Headset Mic1")

                # 3. The next start without --input-device uses the saved name
                core2 = session_core.LiveSessionCore(model=session_core.DEFAULT_MODEL, no_noise=True)
                core2._pya = fake_pya
                self.assertEqual(core2._resolve_input_device(), 1)

                # 4. Device not found -> clear error listing the available ones
                errs_missing: list[str] = []
                core3 = session_core.LiveSessionCore(
                    model=session_core.DEFAULT_MODEL,
                    callbacks=session_core.SessionCallbacks(on_error=errs_missing.append),
                    input_device_spec="NoSuchMic",
                    no_noise=True,
                )
                core3._pya = fake_pya
                self.assertIsNone(core3._resolve_input_device())
                self.assertTrue(errs_missing)
                self.assertIn("USB Headset Mic1", errs_missing[-1])

    def test_mic_toggle_50x_no_thread_or_stream_leak(self) -> None:
        tracker = fake_live.BenchMetricsTracker()
        opened_streams = {"n": 0}
        closed_streams = {"n": 0}

        class _FastStream:
            def __init__(self):
                self._closed = False

            def read(self, num_frames: int, exception_on_overflow: bool = False) -> bytes:
                time.sleep(0.002)
                return b"\x01\x00" * num_frames

            def stop_stream(self) -> None:
                pass

            def close(self) -> None:
                if not self._closed:
                    self._closed = True
                    closed_streams["n"] += 1

        class _CountingPyAudio(fake_live.FakePyAudio):
            def open(self, *, input: bool = False, **kwargs):
                if input:
                    opened_streams["n"] += 1
                    return _FastStream()
                return super().open(input=False, **kwargs)

        fake_pya = _CountingPyAudio(tracker)
        ready = threading.Event()
        base_threads = threading.active_count()

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-fake"}),
            patch.object(
                genai,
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
            for _ in range(50):
                core.set_mic_enabled(True)
                time.sleep(0.006)
                core.set_mic_enabled(False)
                time.sleep(0.006)
            core.stop(allow_force_exit=False)

        self.assertFalse(core.used_force_exit)
        self.assertGreater(opened_streams["n"], 0)
        self.assertEqual(opened_streams["n"], closed_streams["n"])
        self.assertLessEqual(threading.active_count(), base_threads + 1)

    def test_interrupted_while_speaker_writing_flushes_queue_and_stream(self) -> None:
        in_write = threading.Event()
        release_write = threading.Event()
        stream_flushed = threading.Event()
        writes = []

        class _BlockingOutStream:
            def write(self, data: bytes) -> None:
                writes.append(len(data))
                if len(writes) == 1:
                    in_write.set()
                    release_write.wait(timeout=2.0)

            def stop_stream(self) -> None:
                pass

            def start_stream(self) -> None:
                stream_flushed.set()

            def close(self) -> None:
                pass

        class _OutPyAudio(fake_live.FakePyAudio):
            def open(self, *, output: bool = False, **kwargs):
                if output:
                    return _BlockingOutStream()
                return super().open(output=False, **kwargs)

        tracker = fake_live.BenchMetricsTracker()
        core = session_core.LiveSessionCore(model=session_core.DEFAULT_MODEL, no_noise=True)
        core._pya = _OutPyAudio(tracker)
        core._speaker_thread = threading.Thread(target=core._speaker_thread_fn, daemon=True)
        core._speaker_thread.start()

        try:
            # Send enough bytes (>= JITTER_BUFFER_BYTES) to go straight to stream.write
            core._speaker_queue.put_nowait(b"\x10\x00" * (session_core.JITTER_BUFFER_BYTES // 2 + 100))
            self.assertTrue(in_write.wait(2.0), "Speaker never reached stream.write")

            # Queue extra chunks during the write, then interrupt (drain + _SPEAKER_FLUSH)
            core._speaker_queue.put_nowait(b"\x20\x00" * 500)
            core._speaker_queue.put_nowait(b"\x30\x00" * 500)
            while not core._speaker_queue.empty():
                try:
                    core._speaker_queue.get_nowait()
                except queue.Empty:
                    break
            core._speaker_queue.put_nowait(session_core._SPEAKER_FLUSH)
            release_write.set()

            self.assertTrue(stream_flushed.wait(2.0), "Speaker stream was not flushed on interrupt")
            # The drained second and third chunks must not be written
            self.assertEqual(len(writes), 1)
        finally:
            core._stop_event.set()
            core._speaker_queue.put_nowait(session_core._SPEAKER_STOP)
            core._speaker_thread.join(timeout=2.0)
            self.assertFalse(core._speaker_thread.is_alive())

    def test_shutdown_while_mic_stream_opening(self) -> None:
        tracker = fake_live.BenchMetricsTracker()
        opening_entered = threading.Event()
        opened_closed = {"opened": 0, "closed": 0}

        class _SlowOpenStream:
            def __init__(self):
                self._closed = False

            def read(self, num_frames: int, exception_on_overflow: bool = False) -> bytes:
                return b"\x00\x00" * num_frames

            def stop_stream(self) -> None:
                pass

            def close(self) -> None:
                if not self._closed:
                    self._closed = True
                    opened_closed["closed"] += 1

        class _SlowOpenPyAudio(fake_live.FakePyAudio):
            def open(self, *, input: bool = False, **kwargs):
                if input:
                    opening_entered.set()
                    time.sleep(0.25)
                    opened_closed["opened"] += 1
                    return _SlowOpenStream()
                return super().open(input=False, **kwargs)

        fake_pya = _SlowOpenPyAudio(tracker)
        ready = threading.Event()
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-fake"}),
            patch.object(
                genai,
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
            self.assertTrue(opening_entered.wait(2.0), "open() was not called")
            # Call stop() exactly while open() is in progress
            core.stop(allow_force_exit=False)
            time.sleep(0.30)  # wait for the _open_input_checked worker thread to finish closing the stream

        self.assertFalse(core.used_force_exit)
        self.assertEqual(opened_closed["opened"], opened_closed["closed"])


if __name__ == "__main__":
    unittest.main()


class SpeakingAndTranscriptTests(unittest.TestCase):
    def _run(self, core, responses, between=None) -> None:
        scripted = _ScriptedLiveSession(responses)

        async def go():
            task = asyncio.create_task(core._receive_loop(scripted))
            await asyncio.wait_for(scripted._done.wait(), timeout=2.0)
            core._stop_event.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(go())

    def test_input_transcript_final_and_interim_are_forwarded(self) -> None:
        got: list[tuple[str, bool]] = []
        core = session_core.LiveSessionCore(
            model=session_core.DEFAULT_MODEL,
            callbacks=session_core.SessionCallbacks(on_input_transcript=lambda t, i: got.append((t, i))),
            no_noise=True,
        )
        sc = fake_live.FakeServerContent
        self._run(core, [
            fake_live.FakeResponse(server_content=sc(input_transcription=fake_live.FakeTranscription(text="halo "))),
            fake_live.FakeResponse(server_content=sc(turn_complete=True)),
        ])
        self.assertEqual(got, [("halo ", False)])

    def test_speaking_callback_emits_only_on_change(self) -> None:
        events: list[bool] = []
        core = session_core.LiveSessionCore(
            model=session_core.DEFAULT_MODEL,
            callbacks=session_core.SessionCallbacks(on_speaking=events.append),
            no_noise=True,
        )
        core._is_playing_audio = True
        core._is_playing_audio = True
        core._is_playing_audio = False
        self.assertEqual(events, [True, False])

    def test_stop_speaking_drops_rest_of_open_turn_only(self) -> None:
        core = session_core.LiveSessionCore(model=session_core.DEFAULT_MODEL, no_noise=True)
        chunk = lambda: fake_live.FakeResponse(server_content=fake_live.FakeServerContent(
            model_turn=fake_live.FakeModelTurn(parts=[fake_live.FakePart(inline_data=fake_live.FakeInlineData(data=b"\x01\x02" * 50))])))
        core._turn_open = True
        core._speaker_queue.put_nowait(b"\x00\x00")
        core.stop_speaking()
        self.assertTrue(core._drop_turn_audio)
        queued = []
        while not core._speaker_queue.empty():
            queued.append(core._speaker_queue.get_nowait())
        self.assertEqual(queued, [session_core._SPEAKER_FLUSH])  # queued audio is dropped
        self._run(core, [chunk()])
        self.assertTrue(core._speaker_queue.empty())  # new audio of the same turn is ignored
        # the turn is over -> stop does not mute the next one
        core2 = session_core.LiveSessionCore(model=session_core.DEFAULT_MODEL, no_noise=True)
        core2.stop_speaking()
        self.assertFalse(core2._drop_turn_audio)


class StopSpeakingThenMicTests(unittest.TestCase):
    def _wait(self, cond, timeout=3.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_mic_sends_again_right_after_stop_speaking_in_both_modes(self) -> None:
        for half in (True, False):
            with self.subTest(half_duplex=half), patch.object(
                session_core, "HALF_DUPLEX_TAIL_MS", 40
            ), patch.object(session_core, "JITTER_BUFFER_MS", 20):
                tracker = fake_live.BenchMetricsTracker()
                core = session_core.LiveSessionCore(
                    model=session_core.DEFAULT_MODEL, half_duplex=half, no_noise=True
                )
                core._pya = fake_live.FakePyAudio(tracker)
                core._mic_enabled = True
                speaker = threading.Thread(target=core._speaker_thread_fn, daemon=True)
                speaker.start()
                core._turn_open = True
                for _ in range(40):
                    core._speaker_queue.put_nowait(b"\x01\x02" * 4800)
                self.assertTrue(self._wait(lambda: core._is_playing_audio), "speaker did not start")

                core.stop_speaking()
                self.assertTrue(
                    self._wait(lambda: not core._is_playing_audio and core._speaker_queue.empty()),
                    "speaker did not stop after stop_speaking",
                )

                scripted = _ScriptedLiveSession([])

                async def scenario():
                    core._mic_wake_event = asyncio.Event()
                    task = asyncio.create_task(core._mic_loop(scripted))
                    await asyncio.sleep(0.5)
                    core._stop_event.set()
                    core._notify_mic_loop()
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

                asyncio.run(scenario())
                self.assertGreater(len(scripted.audio_sent), 0, "mic did not resume after Stop")
                core._speaker_queue.put_nowait(session_core._SPEAKER_STOP)
                speaker.join(timeout=3.0)
