# pyright: strict
"""Copy the built `reld` to the names that select its linker flavors.

python3 -m ci.install_driver_shims [debug|release] [TARGET-TRIPLE]
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from ci import host_platform
from ci._env import EnvKey
from ci._env import get as env_get

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIMS = ("ld.reld", "ld64.reld")


def install(profile: str, triple: str, target_dir: Path, suffix: str) -> list[Path]:
    directory = target_dir / triple / profile
    source = directory / f"reld{suffix}"
    if not source.is_file():
        raise FileNotFoundError(f"build reld first: {source} is missing")
    return [Path(shutil.copy2(source, directory / f"{name}{suffix}")) for name in SHIMS]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", nargs="?", default="debug")
    parser.add_argument("target", nargs="?", default="")
    args = parser.parse_args(argv)
    # Joining an absolute path keeps it; a relative one is inside the repository.
    target_dir = REPO_ROOT / (env_get(EnvKey.CARGO_TARGET_DIR) or "target")
    suffix = ".exe" if host_platform.is_windows() else ""
    try:
        for path in install(args.profile, args.target, target_dir, suffix):
            print(path)
    except FileNotFoundError as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
