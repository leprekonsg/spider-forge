"""Allow `python -m spider_forge ...` invocation."""

from __future__ import annotations

import sys

from spider_forge.cli import main

if __name__ == "__main__":
    sys.exit(main())
