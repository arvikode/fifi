"""Allow `python -m fifi` invocation."""

import sys

from fifi.cli import main

if __name__ == "__main__":
    sys.exit(main())
