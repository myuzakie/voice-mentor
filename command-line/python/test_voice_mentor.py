import os
# Test fakes deliberately replace attributes and methods.
# pyright: reportAttributeAccessIssue=false, reportIncompatibleMethodOverride=false
import signal
import subprocess
import threading
import time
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
import session_core  # noqa: E402
import tools  # noqa: E402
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

        # Outside file + symlinks (file and directory leaving the repo)
        (self.outside / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
        (self.outside / "nested").mkdir()
        (self.outside / "nested" / "leak.txt").write_text("LEAK", encoding="utf-8")
        (self.repo / "link_outside.txt").symlink_to(self.outside / "secret.txt")
        (self.repo / "link_outside_dir").symlink_to(self.outside, target_is_directory=True)
        (self.repo / "link_env.txt").symlink_to(self.repo / ".env.local")

        self.repo_patch = patch.object(tools, "REPO_ROOT", self.repo)
        self.repo_patch.start()

    def tearDown(self) -> None:
        self.repo_patch.stop()
        self.tmpdir.cleanup()

    def test_valid_file_and_listing(self) -> None:
        listed = tools.list_repo_files()
        self.assertEqual(listed["files"], ["src/Main.java"])

        res = tools.read_repo_file("src/Main.java")
        self.assertEqual(res["path"], "src/Main.java")
        self.assertEqual(res["content"], "class Main {}")

    def test_blocks_path_traversal(self) -> None:
        with self.assertRaises(ValueError):
            tools._resolve_repo_path("../outside/secret.txt")

        read_res = tools.read_repo_file("../outside/secret.txt")
        self.assertIn("error", read_res)

        list_res = tools.list_repo_files("../outside")
        self.assertIn("error", list_res)

    def test_blocks_symlink_outside_repo(self) -> None:
        with self.assertRaises(ValueError):
            tools._resolve_repo_path("link_outside.txt")

        read_res = tools.read_repo_file("link_outside.txt")
        self.assertIn("error", read_res)

        list_res = tools.list_repo_files("link_outside.txt")
        self.assertIn("error", list_res)

    def test_blocks_symlink_directory_outside_repo(self) -> None:
        # Not followed when listing the root
        listed = tools.list_repo_files()
        self.assertEqual(listed["files"], ["src/Main.java"])

        # Rejected when accessed directly or through a subpath
        with self.assertRaises(ValueError):
            tools._resolve_repo_path("link_outside_dir")
        with self.assertRaises(ValueError):
            tools._resolve_repo_path("link_outside_dir/secret.txt")

        self.assertIn("error", tools.list_repo_files("link_outside_dir"))
        self.assertIn("error", tools.read_repo_file("link_outside_dir/secret.txt"))
        self.assertIn("error", tools.read_repo_file("link_outside_dir/nested/leak.txt"))

    def test_prunes_large_excluded_dirs_and_respects_150_file_limit(self) -> None:
        (self.repo / ".git" / "objects").mkdir(parents=True)
        for i in range(400):
            (self.repo / "target" / f"build_{i}.class").write_bytes(b"0")
            (self.repo / ".git" / "objects" / f"obj_{i}").write_bytes(b"0")
        for i in range(180):
            (self.repo / "src" / f"Service{i:03d}.java").write_text("class S {}", encoding="utf-8")

        listed = tools.list_repo_files()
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
            res = tools.read_repo_file("src/Huge.java", max_chars=1200)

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
                read_res = tools.read_repo_file(rel_path)
                self.assertIn("error", read_res)
                list_res = tools.list_repo_files(rel_path)
                self.assertIn("error", list_res)


    def test_excludes_build_venv_node_modules(self) -> None:
        for d in ("build", ".venv", "node_modules"):
            (self.repo / d).mkdir()
            (self.repo / d / "x.java").write_text("class X {}", encoding="utf-8")
        self.assertEqual(tools.list_repo_files()["files"], ["src/Main.java"])
        self.assertIn("error", tools.list_repo_files("node_modules"))
        self.assertEqual(tools.search_code("class X")["count"], 0)


class SearchCodeTests(RepoSecurityTests):
    def test_finds_definitions_case_insensitive_with_line_numbers(self) -> None:
        (self.repo / "src" / "OrderService.java").write_text(
            "@Service\nclass OrderService {\n  @Transactional\n  void pay() {}\n}\n",
            encoding="utf-8",
        )
        res = tools.search_code("@transactional")
        self.assertEqual(res["matches"], ["src/OrderService.java:3: @Transactional"])
        res = tools.search_code("class orderservice", subpath="src")
        self.assertEqual(res["matches"], ["src/OrderService.java:2: class OrderService {"])

    def test_never_reads_secrets_symlinks_or_outside_repo(self) -> None:
        for needle in ("DB_PASS", "SUPABASE_KEY", "PROD_KEY", "TOP_SECRET", "LEAK", "PEM", "JAR"):
            with self.subTest(needle=needle):
                self.assertEqual(tools.search_code(needle)["count"], 0)
        for sub in ("../outside", "link_outside_dir", ".env", "certs/server.pem", "target"):
            with self.subTest(sub=sub):
                res = tools.search_code("x", subpath=sub)
                self.assertTrue("error" in res or res["count"] == 0)
        self.assertIn("error", tools.search_code("TOP_SECRET", subpath="../outside"))

    def test_output_is_capped_and_lines_truncated(self) -> None:
        (self.repo / "src" / "Big.java").write_text(
            "\n".join("hit " + "z" * 500 for _ in range(100)), encoding="utf-8"
        )
        res = tools.search_code("hit", max_results=9999)
        self.assertEqual(res["count"], tools.SEARCH_MAX_RESULTS)
        self.assertTrue(res["truncated"])
        self.assertTrue(all(len(m.split(": ", 1)[1]) <= tools.SEARCH_LINE_CHARS for m in res["matches"]))

    def test_skips_binary_and_oversized_files_and_empty_query(self) -> None:
        (self.repo / "src" / "a.bin").write_bytes(b"needle\x00\x01")
        (self.repo / "src" / "huge.txt").write_text(
            "needle" + "A" * tools.SEARCH_MAX_FILE_BYTES, encoding="utf-8"
        )
        self.assertEqual(tools.search_code("needle")["count"], 0)  # binary (NUL) & >512KB are skipped
        self.assertIn("error", tools.search_code("   "))

    def test_registered_as_tool(self) -> None:
        self.assertIn("search_code", tools.TOOL_MAP)
        self.assertIn("search_code", tools.system_instruction())


class RepoOptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name).resolve()
        p = patch.object(tools, "REPO_ROOT", tools.REPO_ROOT)
        p.start()
        self.addCleanup(p.stop)

    def test_set_repo_root_switches_projects(self) -> None:
        a, b = self.dir / "carleasing", self.dir / "bank"
        a.mkdir(); b.mkdir()
        (a / "A.java").write_text("a"); (b / "B.java").write_text("b")
        tools.set_repo_root(a)
        self.assertEqual(tools.list_repo_files()["files"], ["A.java"])
        self.assertIn("carleasing", tools.system_instruction())
        tools.set_repo_root(b)
        self.assertEqual(tools.list_repo_files()["files"], ["B.java"])
        self.assertNotIn("carleasing", tools.system_instruction())
        with self.assertRaises(ValueError):
            tools.set_repo_root(self.dir / "missing")

    def test_default_root_env_then_cwd_and_no_hardcoded_path(self) -> None:
        code = f"import sys; sys.path.insert(0, {str(Path(__file__).parent)!r}); import tools; print(tools.REPO_ROOT)"
        run = lambda env, cwd: subprocess.run(  # noqa: E731
            [sys.executable, "-c", code], env=env, cwd=cwd, capture_output=True, text=True, check=True
        ).stdout.strip()
        base = {k: v for k, v in os.environ.items() if k != "MENTOR_REPO_ROOT"}
        self.assertEqual(run(base, self.dir), str(self.dir))
        other = self.dir / "other"
        other.mkdir()
        self.assertEqual(run({**base, "MENTOR_REPO_ROOT": str(other)}, self.dir), str(other))
        self.assertNotIn("Banking-Microservices", (Path(__file__).parent / "tools.py").read_text())

    def test_cli_repo_arg_sets_root_and_rejects_missing_dir(self) -> None:
        import argparse

        parser = argparse.ArgumentParser()
        tools.add_repo_arg(parser)
        tools.apply_repo_arg(parser, parser.parse_args(["--repo", str(self.dir)]).repo)
        self.assertEqual(tools.REPO_ROOT, self.dir)
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            tools.apply_repo_arg(parser, str(self.dir / "nope"))


class CliShutdownOrderTests(unittest.TestCase):
    def _run_main(self, argv, mic_on=False, sigint=True, alive=True):
        events: list[str] = []
        handlers: dict = {}
        seen: dict = {}

        class FakeCore:
            def __init__(self, **kw):
                self.kw = kw

            def start(self):
                events.append("core.start")
                seen["root"] = tools.REPO_ROOT
                if sigint:
                    handlers[signal.SIGINT](signal.SIGINT, None)  # simulate Ctrl+C

            def is_alive(self):
                return alive

            def set_mic_enabled(self, on):
                events.append(f"mic:{on}")

            def stop(self):
                events.append("core.stop")

        def fake_signal(sig, handler):
            handlers[sig] = handler
            if handler is signal.SIG_IGN:
                events.append("ignore_signals")

        with patch.object(session_core, "LiveSessionCore", FakeCore), patch.object(
            session_core.signal, "signal", fake_signal
        ), patch.object(session_core.ide_bridge, "ensure_overlay", lambda: events.append("overlay.up") or "proc"), patch.object(
            session_core.ide_bridge, "stop_overlay", lambda p: events.append(f"overlay.down:{p}")
        ), patch.object(tools, "REPO_ROOT", tools.REPO_ROOT), patch("builtins.print"):
            rc = session_core.main(argv, mic_on=mic_on)
        return rc, events, seen

    def test_cleanup_order_exit_code_and_repo_arg(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            rc, events, seen = self._run_main(["--repo", d], mic_on=True)
            self.assertEqual(seen["root"], Path(d).resolve())
        self.assertEqual(rc, 0)
        self.assertEqual(
            events,
            ["overlay.up", "core.start", "mic:True", "ignore_signals", "ignore_signals",
             "core.stop", "overlay.down:proc"],
        )

    def test_main_exits_when_core_thread_dies_without_signal(self) -> None:
        # Without Ctrl+C: the session died by itself (WebSocket dropped / no API key / audio init failed).
        rc, events, _ = self._run_main([], sigint=False, alive=False)
        self.assertEqual(rc, 1)
        self.assertEqual(events[-2:], ["core.stop", "overlay.down:proc"])  # still cleans up

    def test_main_does_not_exit_while_core_alive_until_signal(self) -> None:
        rc, _, _ = self._run_main([], sigint=True, alive=True)
        self.assertEqual(rc, 0)

    def test_voice_mentor_is_thin_wrapper_over_session_core(self) -> None:
        src = (Path(__file__).parent / "voice_mentor.py").read_text()
        self.assertIn("session_core.main(mic_on=True)", src)
        self.assertFalse(hasattr(voice_mentor, "send_realtime"))

    def test_terminate_pya_skipped_while_speaker_thread_alive(self) -> None:
        core = session_core.LiveSessionCore(model="m")
        terminated = []
        core._pya = types.SimpleNamespace(terminate=lambda: terminated.append(1))
        release = threading.Event()
        core._speaker_thread = threading.Thread(target=release.wait, daemon=True)
        core._speaker_thread.start()
        core._terminate_pya()
        self.assertEqual(terminated, [])  # the speaker is still writing: terminate = segfault
        release.set()
        core._speaker_thread.join()
        core._terminate_pya()
        self.assertEqual(terminated, [1])

    def test_mic_stream_closed_only_after_in_flight_read(self) -> None:
        core = session_core.LiveSessionCore(model="m")
        order: list[str] = []
        in_read, finish_read = threading.Event(), threading.Event()

        class Stream:
            def read(self, *_a, **_k):
                in_read.set()
                finish_read.wait()
                order.append("read.done")
                return b"\x00\x00"

        t = threading.Thread(target=core._locked_read, args=(Stream(),))
        t.start()
        in_read.wait()

        def closer():
            with core._mic_stream_lock:
                order.append("close")

        c = threading.Thread(target=closer)
        c.start()
        time.sleep(0.05)
        self.assertEqual(order, [])  # close waits for read to finish
        finish_read.set()
        t.join(); c.join()
        self.assertEqual(order, ["read.done", "close"])


if __name__ == "__main__":
    unittest.main()
