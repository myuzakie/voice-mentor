"""IDE navigation (read & navigate only) + visual overlay client (no PyQt6)."""

import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import time

MAX_CALLOUT_WORDS = 7
MAX_CALLOUT_CHARS = 60
OVERLAY_SOCKET = os.environ.get(
    "VOICE_MENTOR_OVERLAY_SOCKET",
    str(Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "voice-mentor-overlay.sock"),
)


def send_overlay(message: dict, sock_path: str | None = None) -> bool:
    """Send one JSON message to the overlay. Best-effort: False if the overlay is not running."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.connect(sock_path or OVERLAY_SOCKET)
            s.sendall((json.dumps(message) + "\n").encode("utf-8"))
        return True
    except OSError:
        return False


def clamp_label(text: str) -> str:
    words = str(text).split()[:MAX_CALLOUT_WORDS]
    return " ".join(words)[:MAX_CALLOUT_CHARS]


DEFAULT_IDE_CMD = "/usr/bin/openidea --cli"


def _ide_command() -> list[str]:
    return shlex.split(os.environ.get("OPENIDE_CMD") or DEFAULT_IDE_CMD)


def _validated_file(file_path: str) -> Path | dict:
    import tools  # lazy: avoid a circular import with tools.py

    try:
        target = tools._resolve_repo_path(file_path, repo_root=tools.REPO_ROOT)
    except ValueError as exc:
        return {"error": f"Access denied: {exc}"}
    if tools._is_blocked_path(target, repo_root=tools.REPO_ROOT):
        return {"error": "Access denied: sensitive file or excluded directory."}
    if not target.is_file():
        return {"error": f"File not found: {file_path}"}
    return target


def open_in_ide(file_path: str, line: int = 1) -> dict:
    """Open a repo file in the IDE (OpenIDE/IntelliJ) at a given line. Navigation only."""
    target = _validated_file(file_path)
    if isinstance(target, dict):
        return target
    line = max(1, int(line))
    cmd = [*_ide_command(), "--line", str(line), str(target)]
    try:
        # DEVNULL, not a pipe: a forked IDE would inherit the pipe and hold run() until the timeout.
        subprocess.run(
            cmd, check=True, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except FileNotFoundError:
        return {"error": f"IDE command not found: {cmd[0]} (set OPENIDE_CMD)."}
    except (subprocess.SubprocessError, OSError) as exc:
        return {"error": f"Failed to open the IDE: {exc}"}
    return {"opened": target.name, "path": file_path, "line": line}


def show_callout(text: str, line: int | None = None) -> dict:
    """Show a short label (max 7 words) on the screen overlay; it fades out automatically."""
    label = clamp_label(text)
    if not label:
        return {"error": "Callout text is empty."}
    shown = send_overlay({"type": "callout", "text": label, "line": line})
    return {"shown": shown, "text": label}


def highlight_lines(file_path: str, start_line: int, end_line: int, label: str = "") -> dict:
    """Jump to start_line in the IDE and show a line-range callout on the overlay."""
    start_line = max(1, int(start_line))
    end_line = max(start_line, int(end_line))
    res = open_in_ide(file_path, start_line)
    if "error" in res:
        return res
    text = clamp_label(label) or "Look at this part"
    send_overlay(
        {"type": "callout", "text": text, "line": start_line, "end_line": end_line}
    )
    return {**res, "end_line": end_line, "label": text}


def clear_overlay() -> dict:
    """Remove all callouts from the overlay."""
    return {"cleared": send_overlay({"type": "clear"})}


def ensure_overlay() -> subprocess.Popen | None:
    """Run overlay.py in the background if the socket is not active yet. Returns the process (or None)."""
    if send_overlay({"type": "status", "state": "idle"}):
        return None
    script = Path(__file__).with_name("overlay.py")
    try:
        proc = subprocess.Popen([sys.executable, str(script)])
    except OSError as exc:
        print(f"Could not start the overlay: {exc}", file=sys.stderr)
        return None
    for _ in range(20):
        if proc.poll() is not None:
            print("Overlay exited during startup (is PyQt6 installed?). Continuing without it.",
                  file=sys.stderr)
            return None
        if send_overlay({"type": "status", "state": "listening"}):
            return proc
        time.sleep(0.25)
    return proc


def stop_overlay(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
