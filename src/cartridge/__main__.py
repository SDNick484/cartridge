"""``python -m cartridge``: the same command line as ``cartridge``.

The service starts this way (``deploy/alpine/run.sh``), never through the ``cartridge`` console
script: that script's first line names the interpreter by the path the venv was built at, and an
ha-deploy release is built in one place and run from another.
"""

import sys

from cartridge.cli import main

if __name__ == "__main__":
    sys.exit(main())
