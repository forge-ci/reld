"""Show how `crates/reld-core/src` differs from the wild commit reld was forked from.

python3 -m ci.upstream_diff [--stat] [upstream-sha]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UPSTREAM_URL = "https://github.com/wild-linker/wild.git"
UPSTREAM_SHA = "5793935f1d8b05b9a978ce2089e16e718072e9a9"
FETCH_TIMEOUT = 10 * 60


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stat", action="store_true", help="only list changed files")
    parser.add_argument("sha", nargs="?", default=UPSTREAM_SHA)
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        for command in (
            ["init", "-q"],
            ["remote", "add", "origin", UPSTREAM_URL],
            ["fetch", "-q", "--depth", "1", "origin", args.sha],
            ["checkout", "-q", "--detach", "FETCH_HEAD"],
        ):
            subprocess.run(
                ["git", "-C", tmp, *command], check=True, timeout=FETCH_TIMEOUT
            )
        sources = [Path(tmp, "libwild/src"), REPO_ROOT / "crates/reld-core/src"]
        stat = ["--stat"] if args.stat else []
        command = ["git", "diff", "--no-index", *stat, "--", *map(str, sources)]
        status = subprocess.run(command, check=False, timeout=FETCH_TIMEOUT).returncode
    # git exits with 1 when the two trees differ, which is expected here.
    return status if status > 1 else 0


if __name__ == "__main__":
    sys.exit(main())
