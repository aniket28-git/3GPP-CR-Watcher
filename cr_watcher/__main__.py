"""Entry point for `python -m cr_watcher`.

`if __name__ == "__main__":` is Python's equivalent of `int main()`: the
block only runs when this file is executed directly, not when it is imported.
"""

import sys

from cr_watcher.main import main

if __name__ == "__main__":
    sys.exit(main())
