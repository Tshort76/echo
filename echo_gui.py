"""Launcher for the echo desktop GUI.

Run from the repo root:

    python echo_gui.py

Requires the GUI dependencies:

    pip install -r requirements-gui.txt

The CLI entry points (create_audio.py, bulk_generate.py) do not depend on this
file or on PySide6 — the GUI is a separate, optional layer.
"""

import sys


def main() -> int:
    try:
        from gui.app import main as run_app
    except ImportError as exc:  # most likely: PySide6 not installed
        sys.stderr.write(
            "Could not start the echo GUI. Its dependencies may be missing.\n"
            f"  ({exc})\n"
            "Install them with:\n"
            "    pip install -r requirements-gui.txt\n"
        )
        return 1
    if sys.argv[1:] == ["--verify-kokoro"]:
        from gui.verify_kokoro import verify_kokoro

        return verify_kokoro()
    return run_app()


if __name__ == "__main__":
    sys.exit(main())
