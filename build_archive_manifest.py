#!/usr/bin/env python3
"""Build the reviewable archive.org manifest. Does not import or date-fill."""

import sys

from archive_import import main


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--mode" not in argv:
        argv = ["--mode", "manifest", *argv]
    raise SystemExit(main(argv))
