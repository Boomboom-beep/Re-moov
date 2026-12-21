"""python -m pymoov does the same as the pymoov command."""
import sys

from .cli import main

sys.exit(main())
