"""Entrypoint for `python3 -m trader.india`."""

import sys

from trader.india.cli import main

if __name__ == "__main__":
    sys.exit(main())
