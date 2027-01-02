# pyright: strict
"""Build a baseline commit and the current commit the same way, for comparison.

`export` writes both source trees without their git history, so that neither
binary can contain a commit id. `build` compiles them and proves that their
version text is the same. Both record checksums as evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

BUILD_TIMEOUT = 60 * 60
SHA = re.compile(r"[0-9a-f]{40}")
SIDES = ("baseline", "candidate")


class SourcePairError(RuntimeError):
    """The two builds cannot be compared."""


def output(*command: str) -> str:
    result = subprocess.run(
        command, stdout=subprocess.PIPE, text=True, timeout=BUILD_TIMEOUT, check=True
    )
    return result.stdout


def write_checksums(paths: list[Path], destination: Path) -> None:
    """Write the same format as `sha256sum`."""
    lines = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}\n" for path in paths
    ]
    text = "".join(lines)
    print(text, end="")
    destination.write_text(text, encoding="utf-8")


def resolve_commit(revision: str) -> str:
    if SHA.fullmatch(revision) is None:
        raise SourcePairError(f"not a full commit id: {revision!r}")
    commit = output("git", "rev-parse", "--verify", f"{revision}^{{commit}}").strip()
    if commit != revision:
        raise SourcePairError(f"{revision} names {commit}")
    return commit


def export(baseline: str, work: Path, evidence: Path) -> None:
    """Archive both commits and unpack them outside the git checkout."""
    revisions = {"baseline": resolve_commit(baseline), "candidate": "HEAD"}
    evidence.mkdir(parents=True, exist_ok=True)
    archives: list[Path] = []
    for side in SIDES:
        archive = evidence / f"{side}-source.tar"
        tree = work / f"reld-{side}"
        tree.mkdir(parents=True, exist_ok=True)
        output("git", "archive", "--format=tar", f"--output={archive}", revisions[side])
        output("tar", "-xf", str(archive), "-C", str(tree))
        if (tree / ".git").exists():
            raise SourcePairError(f"{tree} is a git checkout")
        archives.append(archive)
    write_checksums(archives, evidence / "source-archives.sha256")


def record_toolchain(evidence: Path) -> None:
    evidence.mkdir(parents=True, exist_ok=True)
    for name, command in (("rustc", ("rustc", "-Vv")), ("cargo", ("cargo", "-V"))):
        text = output(*command)
        (evidence / f"{name}-version.txt").write_text(text, encoding="utf-8")


def build(work: Path, evidence: Path, checksums: str) -> None:
    """Compile both trees and require identical version text."""
    binaries: list[Path] = []
    versions: list[str] = []
    for side in SIDES:
        target = work / f"reld-{side}-target"
        command = ["cargo", "build", "--locked", "--release", "--package", "reld"]
        command += ["--bin", "reld"]
        command += ["--manifest-path", str(work / f"reld-{side}" / "Cargo.toml")]
        command += ["--target-dir", str(target)]
        subprocess.run(command, check=True, timeout=BUILD_TIMEOUT)
        binary = evidence / f"{side}-reld"
        shutil.copyfile(target / "release" / "reld", binary)
        binary.chmod(0o755)
        version = output(str(binary.resolve()), "--version")
        (evidence / f"{side}-version.txt").write_text(version, encoding="utf-8")
        binaries.append(binary)
        versions.append(version)
    if versions[0] != versions[1]:
        raise SourcePairError(f"versions differ: {versions}")
    if "non-git-build" not in versions[0]:
        raise SourcePairError(f"not a build without git: {versions[0]}")
    write_checksums(binaries, evidence / checksums)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "build"):
        command = commands.add_parser(name)
        command.add_argument("--work", type=Path, required=True)
        command.add_argument("--evidence", type=Path, required=True)
        if name == "export":
            command.add_argument("--baseline", required=True, help="full commit id")
            command.add_argument("--record-toolchain", action="store_true")
        else:
            command.add_argument("--checksums", required=True, help="file name")
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            if args.record_toolchain:
                record_toolchain(args.evidence)
            export(args.baseline, args.work, args.evidence)
        else:
            build(args.work, args.evidence, args.checksums)
    except (SourcePairError, subprocess.SubprocessError, OSError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
