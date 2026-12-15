import asyncio
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


def _ensure_optional_deps_stubbed() -> None:
    """Stub google.genai and pyaudio when running unit tests without runtime deps."""
    if "google.genai" not in sys.modules:
        google_mod = sys.modules.setdefault("google", types.ModuleType("google"))
        genai_mod = types.ModuleType("google.genai")
        genai_types_mod = types.ModuleType("google.genai.types")
        genai_mod.types = genai_types_mod
        google_mod.genai = genai_mod
        sys.modules["google.genai"] = genai_mod
        sys.modules["google.genai.types"] = genai_types_mod

    if "pyaudio" not in sys.modules:
        pyaudio_mod = types.ModuleType("pyaudio")
        pyaudio_mod.paInt16 = 8
        sys.modules["pyaudio"] = pyaudio_mod


_ensure_optional_deps_stubbed()
sys.path.insert(0, str(Path(__file__).resolve().parent))
import voice_mentor  # noqa: E402


class RepoSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmpdir.name).resolve()
        self.repo = self.base / "repo"
        self.outside = self.base / "outside"
        self.repo.mkdir()
        self.outside.mkdir()

        # Normal files
        (self.repo / "src").mkdir()
        (self.repo / "src" / "Main.java").write_text("class Main {}", encoding="utf-8")

        # Sensitive files inside repo
        (self.repo / ".env").write_text("DB_PASS=secret", encoding="utf-8")
        (self.repo / ".env.local").write_text("SUPABASE_KEY=secret", encoding="utf-8")
        (self.repo / ".env.production").write_text("PROD_KEY=secret", encoding="utf-8")
        (self.repo / "certs").mkdir()
        (self.repo / "certs" / "server.pem").write_text("PEM", encoding="utf-8")
        (self.repo / "certs" / "app.key").write_text("KEY", encoding="utf-8")
        (self.repo / "certs" / "store.jks").write_text("JKS", encoding="utf-8")
        (self.repo / "certs" / "client.p12").write_text("P12", encoding="utf-8")

        # Excluded directory
        (self.repo / "target").mkdir()
        (self.repo / "target" / "app.jar").write_text("JAR", encoding="utf-8")

        # Outside file + symlinks (file dan direktori keluar repo)
        (self.outside / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
        (self.outside / "nested").mkdir()
        (self.outside / "nested" / "leak.txt").write_text("LEAK", encoding="utf-8")
        (self.repo / "link_outside.txt").symlink_to(self.outside / "secret.txt")
        (self.repo / "link_outside_dir").symlink_to(self.outside, target_is_directory=True)
        (self.repo / "link_env.txt").symlink_to(self.repo / ".env.local")

        self.repo_patch = patch.object(voice_mentor, "REPO_ROOT", self.repo)
        self.repo_patch.start()

    def tearDown(self) -> None:
        self.repo_patch.stop()
        self.tmpdir.cleanup()

    def test_valid_file_and_listing(self) -> None:
        listed = voice_mentor.list_repo_files()
        self.assertEqual(listed["files"], ["src/Main.java"])

        res = voice_mentor.read_repo_file("src/Main.java")
        self.assertEqual(res["path"], "src/Main.java")
        self.assertEqual(res["content"], "class Main {}")

    def test_blocks_path_traversal(self) -> None:
        with self.assertRaises(ValueError):
            voice_mentor._resolve_repo_path("../outside/secret.txt")

        read_res = voice_mentor.read_repo_file("../outside/secret.txt")
        self.assertIn("error", read_res)

        list_res = voice_mentor.list_repo_files("../outside")
        self.assertIn("error", list_res)

    def test_blocks_symlink_outside_repo(self) -> None:
        with self.assertRaises(ValueError):
            voice_mentor._resolve_repo_path("link_outside.txt")

        read_res = voice_mentor.read_repo_file("link_outside.txt")
        self.assertIn("error", read_res)

        list_res = voice_mentor.list_repo_files("link_outside.txt")
        self.assertIn("error", list_res)

    def test_blocks_symlink_directory_outside_repo(self) -> None:
        # Tidak diikuti saat listing root
        listed = voice_mentor.list_repo_files()
        self.assertEqual(listed["files"], ["src/Main.java"])

        # Ditolak jika diakses langsung atau lewat subpath
        with self.assertRaises(ValueError):
            voice_mentor._resolve_repo_path("link_outside_dir")
        with self.assertRaises(ValueError):
            voice_mentor._resolve_repo_path("link_outside_dir/secret.txt")

        self.assertIn("error", voice_mentor.list_repo_files("link_outside_dir"))
        self.assertIn("error", voice_mentor.read_repo_file("link_outside_dir/secret.txt"))
        self.assertIn("error", voice_mentor.read_repo_file("link_outside_dir/nested/leak.txt"))

    def test_prunes_large_excluded_dirs_and_respects_150_file_limit(self) -> None:
        (self.repo / ".git" / "objects").mkdir(parents=True)
        for i in range(400):
            (self.repo / "target" / f"build_{i}.class").write_bytes(b"0")
            (self.repo / ".git" / "objects" / f"obj_{i}").write_bytes(b"0")
        for i in range(180):
            (self.repo / "src" / f"Service{i:03d}.java").write_text("class S {}", encoding="utf-8")

        listed = voice_mentor.list_repo_files()
        self.assertEqual(listed["count"], 150)
        self.assertTrue(listed["truncated"])
        self.assertTrue(all(not f.startswith(("target/", ".git/")) for f in listed["files"]))

    def test_read_repo_file_does_not_read_entire_large_file(self) -> None:
        big_file = self.repo / "src" / "Huge.java"
        big_file.write_text("A" * 200_000, encoding="utf-8")

        read_sizes: list[int] = []
        orig_open = Path.open

        class _TrackingReader:
            def __init__(self, inner):
                self._inner = inner

            def read(self, size=-1):
                read_sizes.append(size)
                return self._inner.read(size)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        def _spy_open(path_self, *args, **kwargs):
            return _TrackingReader(orig_open(path_self, *args, **kwargs))

        with patch.object(Path, "open", _spy_open):
            res = voice_mentor.read_repo_file("src/Huge.java", max_chars=1200)

        self.assertTrue(res["truncated"])
        self.assertEqual(len(res["content"]), 1200)
        self.assertEqual(read_sizes, [1201])

    def test_blocks_sensitive_files_and_symlinks_to_them(self) -> None:
        blocked_paths = [
            ".env",
            ".env.local",
            ".env.production",
            "certs/server.pem",
            "certs/app.key",
            "certs/store.jks",
            "certs/client.p12",
            "link_env.txt",
            "target/app.jar",
        ]
        for rel_path in blocked_paths:
            with self.subTest(rel_path=rel_path):
                read_res = voice_mentor.read_repo_file(rel_path)
                self.assertIn("error", read_res)
                list_res = voice_mentor.list_repo_files(rel_path)
                self.assertIn("error", list_res)


class EchoGateTests(unittest.TestCase):
    def test_half_duplex_skips_when_output_queued_or_playing(self) -> None:
        sent = []

        class FakeSession:
            async def send_realtime_input(self, audio):
                sent.append(audio)

        async def scenario():
            while not voice_mentor.audio_queue_mic.empty():
                voice_mentor.audio_queue_mic.get_nowait()
            while not voice_mentor.audio_queue_output.empty():
                voice_mentor.audio_queue_output.get_nowait()

            voice_mentor.is_playing_audio = False
            await voice_mentor.audio_queue_output.put(b"speaker-audio")
            await voice_mentor.audio_queue_mic.put({"data": b"mic-1", "mime_type": "audio/pcm"})

            task = asyncio.create_task(voice_mentor.send_realtime(FakeSession(), half_duplex=True))
            await asyncio.sleep(0.02)
            self.assertEqual(sent, [])

            # Drain output queue -> mic audio should now be sent
            voice_mentor.audio_queue_output.get_nowait()
            await voice_mentor.audio_queue_mic.put({"data": b"mic-2", "mime_type": "audio/pcm"})
            await asyncio.sleep(0.02)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["data"], b"mic-2")

            # Full-duplex (default) still sends while output is queued
            await voice_mentor.audio_queue_output.put(b"speaker-audio")
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

            task_fd = asyncio.create_task(voice_mentor.send_realtime(FakeSession(), half_duplex=False))
            await voice_mentor.audio_queue_mic.put({"data": b"mic-3", "mime_type": "audio/pcm"})
            await asyncio.sleep(0.02)
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]["data"], b"mic-3")
            task_fd.cancel()
            try:
                await task_fd
            except asyncio.CancelledError:
                pass

        asyncio.run(scenario())


class ToolCallOverlayStatusTests(unittest.TestCase):
    def test_handle_tool_calls_toggles_working_and_listening(self) -> None:
        events: list[str] = []

        class FakeSession:
            async def send_tool_response(self, function_responses):
                events.append(f"send:{len(function_responses)}")

        fc = types.SimpleNamespace(id="call-1", name="dummy_tool", args={})
        tool_call = types.SimpleNamespace(function_calls=[fc])

        def dummy_tool():
            events.append("tool")
            return {"ok": True}

        def fake_send_overlay(msg):
            events.append(f"overlay:{msg.get('state')}")
            return True

        with patch.dict(voice_mentor.TOOL_MAP, {"dummy_tool": dummy_tool}), patch.object(
            voice_mentor.ide_bridge, "send_overlay", side_effect=fake_send_overlay
        ), patch.object(
            voice_mentor.types,
            "FunctionResponse",
            create=True,
            side_effect=lambda **kw: kw,
        ):
            asyncio.run(voice_mentor.handle_tool_calls(FakeSession(), tool_call))

        self.assertEqual(events, ["overlay:working", "tool", "send:1", "overlay:listening"])


if __name__ == "__main__":
    unittest.main()
