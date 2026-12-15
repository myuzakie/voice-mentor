import os
from pathlib import Path
import sys
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ide_bridge  # noqa: E402
import tools  # noqa: E402


class IdeBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name).resolve() / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "A.java").write_text("class A {}")
        (self.repo / ".env").write_text("SECRET=1")
        (Path(self.tmp.name) / "outside.txt").write_text("x")
        p = patch.object(tools, "REPO_ROOT", self.repo)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_open_in_ide_runs_command_with_line(self) -> None:
        with patch.dict(os.environ, {"OPENIDE_CMD": "openide"}), patch(
            "ide_bridge.subprocess.run"
        ) as run:
            res = ide_bridge.open_in_ide("src/A.java", 12)
        self.assertEqual(res["line"], 12)
        run.assert_called_once()
        self.assertEqual(
            run.call_args.args[0],
            ["openide", "--line", "12", str(self.repo / "src" / "A.java")],
        )

    def test_open_in_ide_uses_openidea_cli_default(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "OPENIDE_CMD"}
        with patch.dict(os.environ, env, clear=True), patch(
            "ide_bridge.subprocess.run"
        ) as run:
            res = ide_bridge.open_in_ide("src/A.java", 7)
        self.assertEqual(res["line"], 7)
        self.assertEqual(
            run.call_args.args[0],
            ["/usr/bin/openidea", "--cli", "--line", "7", str(self.repo / "src" / "A.java")],
        )

    def test_rejects_traversal_and_sensitive_files(self) -> None:
        with patch("ide_bridge.subprocess.run") as run:
            for path in ("../outside.txt", ".env", "/etc/passwd", "missing.java"):
                self.assertIn("error", ide_bridge.open_in_ide(path, 1), path)
        run.assert_not_called()

    def test_callout_clamped_to_seven_words(self) -> None:
        with patch("ide_bridge.send_overlay", return_value=True) as send:
            res = ide_bridge.show_callout("satu dua tiga empat lima enam tujuh delapan sembilan")
        self.assertEqual(res["text"], "satu dua tiga empat lima enam tujuh")
        self.assertEqual(send.call_args.args[0]["type"], "callout")

    def test_overlay_missing_is_not_fatal(self) -> None:
        self.assertFalse(ide_bridge.send_overlay({"type": "clear"}, "/tmp/nonexistent.sock"))

    def test_tools_registered(self) -> None:
        for name in ("open_in_ide", "highlight_lines", "show_callout", "clear_overlay"):
            self.assertIn(name, tools.TOOL_MAP)
        self.assertIn("ANTI-CODEGEN", tools.MENTOR_SYSTEM_INSTRUCTION)

    def test_ensure_overlay_noop_when_running(self) -> None:
        with patch("ide_bridge.send_overlay", return_value=True), patch(
            "ide_bridge.subprocess.Popen"
        ) as popen:
            self.assertIsNone(ide_bridge.ensure_overlay())
        popen.assert_not_called()

    def test_ensure_overlay_spawns_and_stop_terminates(self) -> None:
        proc = unittest.mock.MagicMock()
        proc.poll.return_value = None
        with patch("ide_bridge.send_overlay", side_effect=[False, True]), patch(
            "ide_bridge.subprocess.Popen", return_value=proc
        ):
            self.assertIs(ide_bridge.ensure_overlay(), proc)
        ide_bridge.stop_overlay(proc)
        proc.terminate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
