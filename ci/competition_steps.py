# pyright: strict
"""Runner setup for `.github/workflows/linux-linker-competition.yml`."""

from __future__ import annotations

import argparse
import subprocess
import sys
from enum import Enum
from pathlib import Path

from ci.source_pair import SourcePairError, output, resolve_commit

CGROUP_FS = Path("/sys/fs/cgroup")
CONTROLLERS = ("memory", "cpu")
SUDO_TIMEOUT = 60
NO_REPORT = (
    "Linux linker competition did not produce a renderable report; "
    "inspect the evidence artifact."
)


class Trigger(Enum):
    """What started the run. A schedule names no baseline of its own."""

    SCHEDULE = "schedule"
    DISPATCH = "workflow_dispatch"


def baseline(event: Trigger, requested: str) -> str:
    """The commit to compare with: yesterday's main, or the one that was asked for."""
    if event is Trigger.SCHEDULE:
        arguments = ("--first-parent", "--before=24 hours ago", "HEAD")
        requested = output("git", "rev-list", "-1", *arguments).strip()
    return resolve_commit(requested)


def sudo(*command: str, stdin: str | None = None) -> None:
    subprocess.run(
        ["sudo", "--non-interactive", *command],
        input=stdin,
        text=True,
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=SUDO_TIMEOUT,
    )


def cgroup_up(root: Path, filesystem: Path = CGROUP_FS) -> None:
    """Create a root-owned cgroup-v2 group that can measure memory and CPU."""
    available = (filesystem / "cgroup.controllers").read_text(encoding="utf-8").split()
    missing = [name for name in CONTROLLERS if name not in available]
    if missing:
        raise SourcePairError(f"cgroup controllers missing: {', '.join(missing)}")
    enable = " ".join(f"+{name}" for name in CONTROLLERS) + "\n"
    sudo("tee", str(filesystem / "cgroup.subtree_control"), stdin=enable)
    sudo("mkdir", "-p", str(root))
    sudo("tee", str(root / "cgroup.subtree_control"), stdin=enable)


def cgroup_down(root: Path) -> None:
    sudo("rmdir", str(root))


def publish_summary(source: Path, destination: Path) -> None:
    text = source.read_text(encoding="utf-8") if source.is_file() else NO_REPORT + "\n"
    with destination.open("a", encoding="utf-8") as handle:
        handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("baseline")
    command.add_argument("--event", type=Trigger, required=True)
    command.add_argument("--requested", default="", help="full commit id")
    command.add_argument("--github-env", type=Path, required=True)
    for name in ("cgroup-up", "cgroup-down"):
        command = commands.add_parser(name)
        command.add_argument("--root", type=Path, required=True)
    command = commands.add_parser("summary")
    command.add_argument("--source", type=Path, required=True)
    command.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "baseline":
            commit = baseline(args.event, args.requested)
            print(f"baseline {commit}")
            with args.github_env.open("a", encoding="utf-8") as handle:
                handle.write(f"BASELINE_SHA={commit}\n")
        elif args.command == "cgroup-up":
            cgroup_up(args.root)
        elif args.command == "cgroup-down":
            cgroup_down(args.root)
        else:
            publish_summary(args.source, args.destination)
    except (SourcePairError, subprocess.SubprocessError, OSError) as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
