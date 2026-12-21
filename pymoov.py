#!/usr/bin/env python3
"""PyMoov: rebuild an MP4 that is missing its moov atom. Run this file; the work is split into three modules next to it:
pymoov_core.py (the recovery), pymoov_gui.py (the window) and pymoov_cli.py (the command line and the entry point)."""
import sys

from pymoov_cli import main

if __name__ == "__main__":
    sys.exit(main())
