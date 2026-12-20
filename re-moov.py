#!/usr/bin/env python3
"""Re-moov: rebuild an MP4 that is missing its moov atom. Run this file; the work is split into three modules next to it:
re_moov_core.py (the recovery), re_moov_gui.py (the window) and re_moov_cli.py (the command line and the entry point)."""
import sys

from re_moov_cli import main

if __name__ == "__main__":
    sys.exit(main())
