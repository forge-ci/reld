# pyright: strict
"""Set up and run the native Windows GNU leg of phase 1, inside an MSYS2 shell.

python -m ci.phase1_mingw linkers --llvm DIR --lld VERSION --binutils VERSION
python -m ci.phase1_mingw tests --target TRIPLE
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

from ci._env import EnvKey
from ci._env import require as env_require
from ci.phase1_tools import (
    C_MAIN,
    Phase1Error,
    Tool,
    capture,
    cargo,
    log_tests,
    record_versions,
    run,
)

PACKAGE = "mingw-w64-ucrt-x86_64-binutils"
PACKAGE_URL = "https://repo.msys2.org/mingw/ucrt64"
PACKAGE_SHA256 = "631ff3c6d043a4eeca151415c313bda713537d4a7c6807eb7a2d4e7a026df89b"


def cygpath(mode: str, path: str | Path) -> str:
    return capture(["cygpath", mode, path]).strip()


def install_linkers(llvm: Path, binutils: str, temp: Path) -> None:
    """Put LLVM's ld.lld into UCRT64 and replace binutils by the pinned package."""
    shutil.copy2(llvm / "bin/ld.lld.exe", Path(cygpath("-w", "/ucrt64/bin")))
    archive = temp / "binutils.pkg.tar.zst"
    url = f"{PACKAGE_URL}/{PACKAGE}-{binutils}-any.pkg.tar.zst"
    run(["curl", "-fsSL", "-o", archive, url])
    if hashlib.sha256(archive.read_bytes()).hexdigest() != PACKAGE_SHA256:
        raise Phase1Error(f"{url} does not have the pinned checksum")
    run(["pacman", "-U", "--noconfirm", cygpath("-u", archive)])


def smoke_linkers(temp: Path) -> None:
    source = temp / "smoke.c"
    source.write_text(C_MAIN, encoding="utf-8")
    for linker in ("bfd", "lld"):
        program = temp / f"smoke-{linker}.exe"
        run(["clang", source, f"-fuse-ld={linker}", "-o", program])
        run([program])


def native_tests(target: str) -> None:
    run(cargo("build", "--workspace", "--all-targets", "--target", target))
    test = cargo("test", "--target", target)
    reld = [*test, "-p", "reld"]
    libraries = ["-p", "reld-layout-schema", "-p", "reld-diff", "-p", "reld-testkit"]
    log_tests(
        [
            [*test, *libraries, "--all-targets"],
            [*test, "-p", "reld-core", "--lib"],
            [*reld, "--bins"],
            [*reld, "--test", "integration", "--", "acceptance_policy_tests"],
            [*reld, "--test", "acceptance", "--", "--list"],
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    linkers = commands.add_parser("linkers")
    linkers.add_argument("--llvm", type=Path, required=True)
    linkers.add_argument("--lld", required=True)
    linkers.add_argument("--binutils", required=True)
    tests = commands.add_parser("tests")
    tests.add_argument("--target", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "tests":
            native_tests(args.target)
            return 0
        temp = Path(env_require(EnvKey.RUNNER_TEMP))
        install_linkers(args.llvm, args.binutils, temp)
        record_versions(
            [
                Tool(("ld", "--version"), ""),
                Tool(("ld.lld", "--version"), args.lld),
                Tool(("pacman", "-Q", PACKAGE), args.binutils),
            ]
        )
        smoke_linkers(temp)
    except (Phase1Error, subprocess.CalledProcessError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
