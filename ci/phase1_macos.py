# pyright: strict
"""Set up and run the native macOS leg of phase 1. Nothing but reld's links runs here:
the tests come from the archive that the Linux cross build made.

python -m ci.phase1_macos install-lld --xcode APP
python -m ci.phase1_macos linkers --ld VERSION --lld VERSION
python -m ci.phase1_macos tests | sqlite-bridge | self-host
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from ci._env import EnvKey
from ci._env import require as env_require
from ci.phase1_tools import (
    C_MAIN,
    REPO_ROOT,
    Phase1Error,
    Tool,
    capture,
    cargo,
    log_tests,
    record_versions,
    run,
)
from ci.windows_ci import PHASE1_ACCEPTANCE_LIST_FILTER, PHASE1_NATIVE_FILTER

LLVM = "llvm@18"
RELD = REPO_ROOT / "target/debug/reld"
# rustc's default flavor for this target wraps the linker in clang. The direct
# `ld64.lld` flavor hands reld raw ld64 arguments, which it forwards to ld64.lld.
LINKER_FLAVOR = "-Clinker-flavor=ld64.lld"


def llvm_bin() -> Path:
    prefix = subprocess.run(
        ["brew", "--prefix", LLVM], check=True, capture_output=True, text=True
    )
    return Path(prefix.stdout.strip()) / "bin"


def install_lld(xcode: str) -> None:
    run(["sudo", "xcode-select", "-s", xcode])
    run(["brew", "install", LLVM])
    with Path(env_require(EnvKey.GITHUB_PATH)).open("a", encoding="utf-8") as handle:
        handle.write(f"{llvm_bin()}\n")


def check_linkers(ld_version: str, lld_version: str, temp: Path) -> None:
    lld = llvm_bin() / "ld64.lld"
    record_versions(
        [
            Tool(("xcrun", "ld", "-v"), ld_version, lines=2),
            Tool((str(lld), "--version"), lld_version),
        ]
    )
    source = temp / "smoke.c"
    source.write_text(C_MAIN, encoding="utf-8")
    for name, flags in (("apple-ld", []), ("lld", [f"-fuse-ld={lld}"])):
        program = temp / f"smoke-{name}"
        run(["clang", source, *flags, "-o", program])
        run([program])


def native_tests() -> None:
    archive = ["--archive-file", env_require(EnvKey.PHASE1_NEXTEST_ARCHIVE)]
    archive += ["--workspace-remap", env_require(EnvKey.GITHUB_WORKSPACE)]
    options = ["--profile", "ci", "--no-fail-fast", "--color", "never"]
    nextest = ["soldr", "cargo", "nextest"]
    listing = ["--color", "never", "-E", PHASE1_ACCEPTANCE_LIST_FILTER]
    log_tests(
        [
            [*nextest, "run", *archive, *options, "-E", PHASE1_NATIVE_FILTER],
            [*nextest, "list", *archive, *listing],
        ]
    )


def linker_environment() -> dict[EnvKey, str]:
    if not RELD.is_file():
        raise Phase1Error(f"{RELD} is missing")
    return {
        EnvKey.CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER: str(RELD),
        EnvKey.CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS: LINKER_FLAVOR,
    }


def sqlite_bridge() -> None:
    project = REPO_ROOT / "ci/e2e/sqlite-bridge"
    build = cargo("build", "--bin", "app")
    run(build, values=linker_environment(), cwd=project)
    output = capture([project / "target/debug/app"], cwd=project)
    for marker in ("OK", "linked SQLite"):
        if marker not in output:
            raise Phase1Error(f"the linked program did not print {marker!r}")


def self_host() -> None:
    """Link reld with reld. The successful link is the proof.

    Do not run the result: on a macOS host reld hands every invocation, also
    `--version`, to ld64.lld, so it cannot print its own version.
    """
    run(cargo("build", "-p", "reld", "--bin", "reld"), values=linker_environment())
    if "Mach-O" not in capture(["file", RELD]):
        raise Phase1Error(f"{RELD} is not a Mach-O file")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install-lld")
    install.add_argument("--xcode", required=True)
    linkers = commands.add_parser("linkers")
    linkers.add_argument("--ld", required=True)
    linkers.add_argument("--lld", required=True)
    simple = {
        "tests": native_tests,
        "sqlite-bridge": sqlite_bridge,
        "self-host": self_host,
    }
    for name in simple:
        commands.add_parser(name)
    args = parser.parse_args(argv)
    try:
        if args.command == "install-lld":
            install_lld(args.xcode)
        elif args.command == "linkers":
            check_linkers(args.ld, args.lld, Path(env_require(EnvKey.RUNNER_TEMP)))
        else:
            simple[args.command]()
    except (Phase1Error, subprocess.CalledProcessError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
