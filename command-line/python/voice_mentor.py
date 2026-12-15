"""CLI voice mentor: pembungkus tipis di atas session_core (mic aktif sejak awal)."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_core  # noqa: E402

if __name__ == "__main__":
    sys.exit(session_core.main(mic_on=True))
