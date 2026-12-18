"""Module entrypoint: `python3 -m dalmuti4`.

# oft: impl -> req~rt.build-release-run~1
"""

from __future__ import annotations

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
