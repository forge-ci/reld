# pyright: strict
"""Publish the link corpus report on the `benchmark-stats` branch (reld#185).

Only `corpus/` is written; benchmark-stats.yml owns the other files there. When
another publisher wins the race the branch is fetched again. It is never
force-pushed, because that would drop the benchmark files.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ci._env import EnvKey
from ci._env import get as env_get
from ci._env import require as env_require

BRANCH = "benchmark-stats"
AUTHOR = "github-actions[bot]"
AUTHOR_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


@dataclass(frozen=True)
class Limits:
    """How long and how often to try."""

    attempts: int = 3
    retry_seconds: int = 10
    git_timeout_seconds: int = 5 * 60


LIMITS = Limits()


def git(*args: str, cwd: Path | None = None) -> int:
    """Run git and return its exit code. The arguments may hold the token."""
    command = ["git", *args]
    timeout = LIMITS.git_timeout_seconds
    return subprocess.run(command, cwd=cwd, timeout=timeout, check=False).returncode


def require_git(*args: str, cwd: Path | None = None) -> None:
    if git(*args, cwd=cwd) != 0:
        raise RuntimeError(f"git {args[0]} failed")


def publish_once(source: Path, remote: str, sha: str, checkout: Path) -> bool:
    """Commit `source` as `corpus/` and push it. False if the push was rejected."""
    found = git("ls-remote", "--exit-code", "--heads", remote, BRANCH)
    if found == 0:
        require_git("clone", "--depth", "1", "--branch", BRANCH, remote, str(checkout))
    elif found == 2:  # the branch does not exist yet
        require_git("init", "-b", BRANCH, str(checkout))
        require_git("remote", "add", "origin", remote, cwd=checkout)
    else:
        raise RuntimeError("git ls-remote failed")
    target = checkout / "corpus"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    require_git("config", "user.name", AUTHOR, cwd=checkout)
    require_git("config", "user.email", AUTHOR_EMAIL, cwd=checkout)
    require_git("add", "corpus", cwd=checkout)
    if git("diff", "--cached", "--quiet", cwd=checkout) == 0:
        print("corpus unchanged")
        return True
    message = f"chore: publish link corpus for {sha}"
    require_git("commit", "-m", message, cwd=checkout)
    return git("push", "origin", f"HEAD:{BRANCH}", cwd=checkout) == 0


def publish(
    source: Path,
    remote: str,
    sha: str,
    pause: Callable[[float], None] = time.sleep,
) -> None:
    for attempt in range(1, LIMITS.attempts + 1):
        with tempfile.TemporaryDirectory() as directory:
            if publish_once(source, remote, sha, Path(directory, "checkout")):
                return
        print(f"push rejected (attempt {attempt})", flush=True)
        if attempt < LIMITS.attempts:
            pause(LIMITS.retry_seconds)
    raise RuntimeError(f"push rejected {LIMITS.attempts} times")


def publication_report(
    title: str, sha: str, outcome: str, destination: str, now: datetime
) -> str:
    """The job summary table of a workflow that publishes to the branch."""
    return "\n".join(
        (
            f"### {title}",
            "",
            "| Field | Value |",
            "|:------|:------|",
            f"| source SHA | {sha} |",
            f"| generated timestamp | {now:%Y-%m-%dT%H:%M:%SZ} |",
            f"| publish outcome | {outcome or 'not-run'} |",
            f"| destination | {destination} |",
            "",
        )
    )


def report(sha: str, repository: str, outcome: str, now: datetime) -> str:
    destination = f"https://github.com/{repository}/tree/{BRANCH}/corpus"
    return publication_report("Corpus publication", sha, outcome, destination, now)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("publish")
    command.add_argument("--source", type=Path, required=True)
    command = commands.add_parser("report")
    command.add_argument("--outcome", default="")
    args = parser.parse_args(argv)

    sha = env_require(EnvKey.GITHUB_SHA)
    repository = env_require(EnvKey.GITHUB_REPOSITORY)
    if args.command == "publish":
        token = env_require(EnvKey.GH_TOKEN)
        remote = f"https://x-access-token:{token}@github.com/{repository}.git"
        try:
            publish(args.source, remote, sha)
        except RuntimeError as error:
            print(f"::error::{error}")
            return 1
        return 0
    text = report(sha, repository, args.outcome, datetime.now(timezone.utc))
    print(text)
    summary = env_get(EnvKey.GITHUB_STEP_SUMMARY)
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
