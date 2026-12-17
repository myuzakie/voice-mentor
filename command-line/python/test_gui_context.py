"""Test logika GUI murni (tanpa Qt): chip dari repo, label tool, kurasi perangkat mikrofon."""

import tempfile
import unittest
from pathlib import Path

import gui_context as gc
from gui_strings import STR


class SuggestChipsTests(unittest.TestCase):
    def test_generic_when_no_known_files(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            chips = gc.suggest_chips(Path(d))
        self.assertEqual([c[0] for c in chips], [STR["chip_arch"], STR["chip_flow"]])

    def test_uses_files_present_in_repo_not_hardcoded(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pom.xml").write_text("<x/>")
            (Path(d) / "Dockerfile").write_text("FROM x")
            chips = gc.suggest_chips(Path(d))
        labels = [c[0] for c in chips]
        self.assertEqual(len(chips), 3)
        self.assertIn("Jelaskan pom.xml", labels)
        self.assertIn("Jelaskan Dockerfile", labels)
        self.assertTrue(all(prompt for _, prompt in chips))


class ToolActivityTests(unittest.TestCase):
    def test_read_file_short_and_full(self) -> None:
        short, full = gc.tool_activity("read_repo_file({'path': 'services/pay/pom.xml'})")
        self.assertEqual(short, "Membaca…")
        self.assertEqual(full, "Membaca pom.xml…")

    def test_unknown_tool_and_garbage_fall_back(self) -> None:
        self.assertEqual(gc.tool_activity("aneh({'x': 1})")[0], STR["detail_tool"])
        self.assertEqual(gc.tool_activity("bukan panggilan")[0], STR["detail_tool"])


class CurateInputsTests(unittest.TestCase):
    DEVS = [
        (0, "alsa_input.pci-0000_03_00.6.analog-stereo"),
        (1, "alsa_output.pci-0000_03_00.6.analog-stereo.monitor"),
        (2, "default"),
        (3, "Default Source"),
        (4, "mystery_usb_device.v2"),
        (5, "USB Microphone"),
    ]

    def test_hides_only_proven_outputs_and_dedups_default(self) -> None:
        known_in = {"alsa_input.pci-0000_03_00.6.analog-stereo": "Built-in Audio"}
        known_out = {"alsa_output.pci-0000_03_00.6.analog-stereo"}
        rows = gc.curate_inputs(self.DEVS, known_in, known_out, active=None, show_all=False)
        idxs = [r[0] for r in rows]
        self.assertNotIn(1, idxs)  # monitor dari sink yang diketahui
        self.assertEqual(idxs.count(2) + idxs.count(3), 1)  # default tidak ganda
        self.assertIn(4, idxs)  # tak dikenali -> tetap tampil, label netral
        self.assertEqual(dict((r[0], r[1]) for r in rows)[4], "Perangkat 4")
        self.assertEqual(dict((r[0], r[1]) for r in rows)[0], "Built-in Audio")
        self.assertEqual(dict((r[0], r[1]) for r in rows)[5], "USB Microphone")

    def test_show_all_and_active_device_never_hidden(self) -> None:
        known_out = {"alsa_output.pci-0000_03_00.6.analog-stereo"}
        rows = gc.curate_inputs(self.DEVS, {}, known_out, active=1, show_all=False)
        self.assertIn(1, [r[0] for r in rows])
        rows = gc.curate_inputs(self.DEVS, {}, known_out, active=None, show_all=True)
        self.assertIn(1, [r[0] for r in rows])

    def test_no_api_data_shows_everything(self) -> None:
        rows = gc.curate_inputs(self.DEVS, {}, set(), active=None, show_all=False)
        self.assertEqual(len(rows), 5)  # semua kecuali satu duplikat default


if __name__ == "__main__":
    unittest.main()
