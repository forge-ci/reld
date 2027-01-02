# pyright: strict
"""Install the pinned cargo-nextest where Soldr's Cargo finds it.

python3 -m ci.install_nextest VERSION [--cargo-home DIR]

The Linux job that writes the test archive and the runners that replay it must
use the same version, so both install it instead of using the one Soldr brings.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from ci import host_platform

BASE_URL = "https://get.nexte.st"


def asset() -> str:
    """get.nexte.st's name for this host's archive."""
    if host_platform.is_windows():
        return "windows-tar"
    return "mac" if host_platform.is_macos() else "linux"


def extract(archive: Path, directory: Path) -> Path:
    """Unpack the one program in `archive` into `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as handle:
        for member in handle:
            name = Path(member.name).name
            source = handle.extractfile(member) if member.isfile() else None
            if source is None or Path(name).stem != "cargo-nextest":
                continue
            destination = directory / name
            with source, destination.open("wb") as output:
                shutil.copyfileobj(source, output)
            destination.chmod(0o755)
            return destination
    raise RuntimeError(f"{archive} contains no cargo-nextest")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--cargo-home", default="")
    args = parser.parse_args(argv)
    home = Path(args.cargo_home) if args.cargo_home else Path.home() / ".cargo"
    url = f"{BASE_URL}/{args.version}/{asset()}"
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory, "nextest.tar.gz")
        command = ["curl", "-fsSL", "--retry", "3", "-o", str(archive), url]
        subprocess.run(command, check=True)
        print(extract(archive, home / "bin"))
    reported = subprocess.run(
        ["soldr", "cargo", "--locked", "nextest", "--version"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    print(reported)
    if args.version not in reported:
        print(f"::error::Soldr does not run cargo-nextest {args.version}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
