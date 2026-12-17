"""CLI voice mentor: a thin wrapper over session_core (mic on from the start)."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_core  # noqa: E402

if __name__ == "__main__":
    sys.exit(session_core.main(mic_on=True))
