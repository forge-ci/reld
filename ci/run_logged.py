# pyright: strict
"""Run a command, show its output, and also keep it in a file.

python3 -m ci.run_logged --log FILE [--append] -- COMMAND [ARGUMENT ...]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path


def run_logged(command: Sequence[str], log: Path, *, append: bool = False) -> int:
    """Run `command` with stdout and stderr joined. Return its exit code."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab" if append else "wb") as handle:
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        ) as process:
            assert process.stdout is not None
            for line in process.stdout:
                handle.write(line)
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            return process.wait()


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--append", action="store_true")
    if "--" not in arguments:
        parser.error("put `--` before the command")
    split = arguments.index("--")
    args = parser.parse_args(arguments[:split])
    command = arguments[split + 1 :]
    if not command:
        parser.error("no command given")
    return run_logged(command, args.log, append=args.append)


if __name__ == "__main__":
    sys.exit(main())
