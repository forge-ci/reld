# pyright: strict
"""The cross-built phase 1 package: the nextest archive and the reld binaries.

python3 -m ci.phase1_package build --target TRIPLE --format PE32 BINARY ...
python3 -m ci.phase1_package handoff --name ARTIFACT --github-output FILE BINARY ...
python3 -m ci.phase1_package fetch --name ARTIFACT --attempt N --github-output FILE
python3 -m ci.phase1_package stage BINARY ...

Linux builds the package once. The Windows and macOS runners fetch it from the
Forge artifact cache, and from the GitHub artifact when the cache is unavailable.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

from ci._env import EnvKey
from ci._env import require as env_require
from ci.phase1_tools import Phase1Error, capture, run

ARCHIVE = "phase1-tests.tar.zst"
BUILT = Path("package")
FETCHED = Path("phase1-package")
TRANSFER = ".github/scripts/forge_artifact_transfer.py"
SIX_HOURS = 6 * 60 * 60


def build(target: str, binaries: list[str], binary_format: str) -> None:
    BUILT.mkdir(parents=True, exist_ok=True)
    archive = BUILT / ARCHIVE
    run(
        ["soldr", "cargo", "nextest", "archive", "--locked", "--workspace"]
        + ["--target", target, "--archive-file", str(archive)]
        + ["--archive-format", "tar-zst"]
    )
    if not archive.stat().st_size:
        raise Phase1Error(f"{archive} is empty")
    for name in binaries:
        binary = Path(shutil.copy2(Path("target", target, "debug", name), BUILT))
        if binary_format not in capture(["file", binary]):
            raise Phase1Error(f"{binary} is not a {binary_format} file")


def key(name: str, attempt: str) -> str:
    return f"reld/{env_require(EnvKey.GITHUB_RUN_ID)}/{attempt}/{name}.tar"


def transfer(*arguments: str) -> bool:
    return not subprocess.run([sys.executable, TRANSFER, *arguments]).returncode


def handoff(name: str, binaries: list[str]) -> list[str]:
    """Upload the package. Return the step's outputs."""
    attempt = env_require(EnvKey.GITHUB_RUN_ATTEMPT)
    paths = [word for path in (ARCHIVE, *binaries) for word in ("--path", path)]
    options = ["--oidc", "--compress", "auto", "--ttl-secs", str(SIX_HOURS)]
    where = ["--key", key(name, attempt), "--base-dir", str(BUILT)]
    if transfer("handoff", *where, *options, *paths):
        return [f"{name}={attempt}", "uploaded=true"]
    print("::warning::The Forge artifact cache took no upload; using a GitHub artifact")
    return ["uploaded=false"]


def fetch(name: str, attempt: str) -> list[str]:
    """Download what `handoff` uploaded. Return the step's outputs."""
    options = ["--oidc", "--extract", "--dest", str(FETCHED), "--wait-secs", "30"]
    if transfer("fetch", *options, "--key", key(name, attempt)):
        return ["fetched=true"]
    print("::warning::The Forge artifact cache has no package; using a GitHub artifact")
    return ["fetched=false"]


def stage(binaries: list[str]) -> None:
    """Put the cross-built binaries where a native build would have put them."""
    directory = Path("target/debug")
    directory.mkdir(parents=True, exist_ok=True)
    for name in binaries:
        Path(shutil.copy2(FETCHED / name, directory)).chmod(0o755)


def write_outputs(path: Path, outputs: list[str]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.writelines(f"{line}\n" for line in outputs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--target", required=True)
    builder.add_argument("--format", required=True)
    sender = commands.add_parser("handoff")
    receiver = commands.add_parser("fetch")
    receiver.add_argument("--attempt", required=True)
    for command in (sender, receiver):
        command.add_argument("--name", required=True)
        command.add_argument("--github-output", type=Path, required=True)
    for command in (builder, sender, commands.add_parser("stage")):
        command.add_argument("binaries", nargs="+", metavar="BINARY")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            build(args.target, args.binaries, args.format)
        elif args.command == "handoff":
            write_outputs(args.github_output, handoff(args.name, args.binaries))
        elif args.command == "fetch":
            write_outputs(args.github_output, fetch(args.name, args.attempt))
        else:
            stage(args.binaries)
    except (Phase1Error, subprocess.CalledProcessError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
