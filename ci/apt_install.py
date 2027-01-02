# pyright: strict
"""Install Debian or Ubuntu packages on a CI runner.

python3 -m ci.apt_install PACKAGE[=VERSION] ...
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

TIMEOUT = 15 * 60


def commands(packages: list[str], *, root: bool, minimal: bool) -> list[list[str]]:
    """The apt calls that install `packages`. Containers run as root without sudo."""
    prefix = [] if root else ["sudo"]
    apt = [*prefix, "env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]
    options = ["--no-install-recommends"] if minimal else []
    return [[*apt, "update"], [*apt, "install", "-y", *options, *packages]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="+", metavar="PACKAGE")
    parser.add_argument("--no-install-recommends", action="store_true")
    args = parser.parse_args(argv)
    for command in commands(
        args.packages, root=os.geteuid() == 0, minimal=args.no_install_recommends
    ):
        print("+", *command, flush=True)
        subprocess.run(command, check=True, timeout=TIMEOUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
