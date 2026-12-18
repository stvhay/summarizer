"""Enable `python3 -m summarizer` invocation."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
