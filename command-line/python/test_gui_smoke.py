"""Offscreen GUI smoke test. Runs in a subprocess so PyQt6 does not leak into the headless tests (test_session_core)."""

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent

SCRIPT = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from PyQt6.QtCore import QAbstractAnimation, QTimer
from PyQt6.QtWidgets import QApplication
import floating_voice_mentor as fvm

app = QApplication([])

class Stub:
    half_duplex = False
    model = "m"
    active_device_index = None
    def list_input_devices(self): return []
    def send_text_message(self, t): pass
    def set_mic_enabled(self, v): pass
    def start(self): pass
    stopped = 0
    def stop_speaking(self): Stub.stopped += 1

def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        app.processEvents(); time.sleep(0.01)

def busy(w):
    return (
        [t for t in w.findChildren(QTimer) if t.isActive()],
        [a for a in w.findChildren(QAbstractAnimation) if a.state() == QAbstractAnimation.State.Running],
    )

b = fvm.MentorBridge()
win = fvm.FloatingMentorWindow(Stub(), b)
win.show(); pump(0.5)
b.status_changed.emit("Connected"); pump(0.5)
assert busy(win) == ([], []), "timer/animation active while idle"

win.mic_btn.setChecked(True); b.mic_state_changed.emit(True); pump(0.1)
b.mic_level_changed.emit(0.5, 0.6); pump(0.3)  # ring follows RMS; 90 ms animation then stops
assert win.mic_btn._mode == "listening" and busy(win) == ([], []), "mic ring left a timer/animation running"
win.mic_btn.setChecked(False); b.mic_state_changed.emit(False); pump(0.1)
assert win.mic_btn._mode == "off" and busy(win) == ([], [])

# live transcript -> final user bubble when the tutor starts responding
n0 = len(win.chat.items())
b.input_transcript.emit("explain ", False); b.input_transcript.emit("shutdown", True); pump(0.05)
assert win.transcript.isVisibleTo(win.panel.content) and "shutdown" in win.transcript.text()
b.typing_changed.emit(True); pump(0.05)
assert not win.transcript.isVisibleTo(win.panel.content)
assert len(win.chat.items()) == n0 and win.chat.items()[-1].role == "user"  # chips dropped when the user speaks
assert win._chips is None
b.typing_changed.emit(False)

# tutor speaking -> the mic button becomes Stop and calls stop_speaking
b.speaking_changed.emit(True); pump(0.05)
assert win.mic_btn._mode == "speaking" and "Speaking" in win.status_indicator._label()
win.mic_btn.click(); pump(0.05)
assert Stub.stopped == 1, "a click while speaking must cut the voice"
b.speaking_changed.emit(False); pump(0.1)
assert busy(win) == ([], [])

b.typing_changed.emit(True); pump(0.1)
b.typing_changed.emit(False); pump(0.1)
assert busy(win) == ([], []), "typing indicator did not stop"

g = win.geometry(); right, cy = g.x() + g.width(), g.y() + g.height() // 2
win._collapse(); pump(0.6)
g2 = win.geometry()
assert not win._expanded and g2.x() + g2.width() == right and abs(g2.y() + g2.height() // 2 - cy) <= 1, "dock moved on collapse"
win._expand(); pump(0.6)
g3 = win.geometry()
assert win._expanded and win.panel.isVisible() and g3.x() + g3.width() == right, "dock moved on expand"
assert busy(win) == ([], []), "morph animation did not stop"
print("OK")
"""


class GuiSmokeTest(unittest.TestCase):
    def test_idle_and_morph(self) -> None:
        if importlib.util.find_spec("PyQt6") is None:  # find_spec: do not load PyQt6 in this process
            self.skipTest("PyQt6 is not installed")
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "GEMINI_API_KEY": "test-fake-key"}
        res = subprocess.run(
            [sys.executable, "-c", SCRIPT, str(HERE)], env=env, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(res.returncode, 0, res.stderr[-2000:])
        self.assertIn("OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
