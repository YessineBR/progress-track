#!/usr/bin/env python3
"""Thin launcher. All logic lives in the progress_track package."""
import sys
import os

# Ensure the package is importable regardless of cwd
_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)

from progress_track import CheckpointPlugin  # noqa: F401  (re-export)
from progress_track.cli import main

if __name__ == "__main__":
    sys.exit(main())
