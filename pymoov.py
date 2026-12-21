#!/usr/bin/env python3
"""PyMoov: rebuild an MP4 that is missing its moov atom. Run this file from a checkout of the repository; the work is
done by the pymoov package next to it (core.py: the recovery, gui.py: the window, cli.py: the command line)."""
import sys

from pymoov.cli import main

if __name__ == "__main__":
    sys.exit(main())
