# pyright: strict
"""Shell-free steps of `.github/workflows/benchmark-stats.yml`."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from ci import apt_install
from ci._env import EnvKey, child_env
from ci._env import get as env_get
from ci._env import require as env_require
from ci.corpus_publish import AUTHOR, AUTHOR_EMAIL, BRANCH, publication_report

INSTALL_TIMEOUT = 30 * 60
LINUX_PACKAGES = ["clang", "lld", "mold", "python3-pil"]
# wild-linker 0.11.0 (2026-10-24) needs a newer rustc than the pinned 1.98.1.
# This is the same version as in ci/linker_setup.py.
WILD_VERSION = "0.9.0"


def run(*command: str, cwd: Path | None = None) -> None:
    print("+", *command, flush=True)
    subprocess.run(command, cwd=cwd, check=True, timeout=INSTALL_TIMEOUT)


def require_tools(*names: str) -> None:
    missing = [name for name in names if shutil.which(name) is None]
    if missing:
        raise RuntimeError(f"missing linkers: {', '.join(missing)}")


def linux_linkers(cargo_bin: Path) -> None:
    apt_install.main(LINUX_PACKAGES)
    run("cargo", "install", "--locked", "wild-linker", "--version", WILD_VERSION)
    wild = shutil.which("wild")
    if wild is None:
        raise RuntimeError("cargo install did not provide wild")
    link = cargo_bin / "ld.wild"
    link.unlink(missing_ok=True)
    link.symlink_to(wild)
    require_tools("ld.lld", "ld.mold", "ld.wild")


def brew(*arguments: str, check: bool = True) -> str:
    """Homebrew without its self-update, which is slow and can fail."""
    environment = {
        **child_env(),
        "HOMEBREW_NO_AUTO_UPDATE": "1",
        "HOMEBREW_NO_REQUIRE_TAP_TRUST": "1",
    }
    print("+ brew", *arguments, flush=True)
    result = subprocess.run(
        ["brew", *arguments],
        stdout=subprocess.PIPE,
        text=True,
        check=check,
        timeout=INSTALL_TIMEOUT,
        env=environment,
    )
    print(result.stdout, end="")
    return result.stdout.strip()


def macos_linkers(github_path: Path) -> None:
    brew("untap", "aws/tap", check=False)
    brew("install", "llvm", "lld")
    directories = [Path(brew("--prefix", name), "bin") for name in ("llvm", "lld")]
    for directory, tool in zip(directories, ("clang", "ld64.lld"), strict=True):
        if not (directory / tool).exists():
            raise RuntimeError(f"{directory / tool} is missing")
    with github_path.open("a", encoding="utf-8") as handle:
        handle.writelines(f"{directory}\n" for directory in directories)


def verify_driver(path: Path) -> None:
    """Artifacts lose the executable bit, so set it again."""
    if not path.is_file():
        raise RuntimeError(f"{path} was not downloaded")
    path.chmod(path.stat().st_mode | 0o111)
    print(f"Using cross-built driver: {path}")


def publish(source: Path, remote: str, sha: str) -> None:
    """Replace the whole branch with `source`. It keeps no history on purpose."""
    with tempfile.TemporaryDirectory() as directory:
        checkout = Path(directory, "checkout")
        shutil.copytree(source, checkout)
        for command in (
            ("init", "-b", BRANCH),
            ("config", "user.name", AUTHOR),
            ("config", "user.email", AUTHOR_EMAIL),
            ("add", "."),
            ("commit", "-q", "-m", f"chore: publish benchmark stats for {sha}"),
            # `remote` holds the token, so these commands are not printed.
            ("remote", "add", "origin", remote),
            ("push", "--force", "origin", BRANCH),
        ):
            result = subprocess.run(
                ["git", *command], cwd=checkout, check=False, timeout=INSTALL_TIMEOUT
            )
            if result.returncode != 0:
                raise RuntimeError(f"git {command[0]} failed")


def report(outcome: str, *, default_branch: bool) -> str:
    repository = env_require(EnvKey.GITHUB_REPOSITORY)
    destination = f"https://github.com/{repository}/tree/{BRANCH}"
    if not default_branch:
        outcome, destination = "skipped (not default branch)", "raw artifacts only"
    return publication_report(
        "Benchmark publication",
        env_require(EnvKey.GITHUB_SHA),
        outcome,
        destination,
        datetime.now(timezone.utc),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("linux-linkers")
    command.add_argument("--cargo-bin", type=Path, default=Path.home() / ".cargo/bin")
    command = commands.add_parser("macos-linkers")
    command.add_argument("--github-path", type=Path, required=True)
    command = commands.add_parser("verify-driver")
    command.add_argument("path", type=Path)
    command = commands.add_parser("publish")
    command.add_argument("--source", type=Path, required=True)
    command = commands.add_parser("report")
    command.add_argument("--outcome", default="")
    command.add_argument("--default-branch", choices=("true", "false"), required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "linux-linkers":
            linux_linkers(args.cargo_bin)
        elif args.command == "macos-linkers":
            macos_linkers(args.github_path)
        elif args.command == "verify-driver":
            verify_driver(args.path)
        elif args.command == "publish":
            token = env_require(EnvKey.GH_TOKEN)
            repository = env_require(EnvKey.GITHUB_REPOSITORY)
            remote = f"https://x-access-token:{token}@github.com/{repository}.git"
            publish(args.source, remote, env_require(EnvKey.GITHUB_SHA))
        else:
            text = report(args.outcome, default_branch=args.default_branch == "true")
            print(text)
            summary = env_get(EnvKey.GITHUB_STEP_SUMMARY)
            if summary:
                with Path(summary).open("a", encoding="utf-8") as handle:
                    handle.write(text)
    except (RuntimeError, subprocess.SubprocessError, OSError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
