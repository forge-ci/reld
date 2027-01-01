"""Make a failed nightly visible: open or update one GitHub issue.

    python -m ci.nightly_report --needs "$NEEDS"

Runs at the end of release.yml's scheduled dry run. `NEEDS` is `toJSON(needs)`.
It also reads the latest scheduled run of the other nightly workflows. Needs
GH_TOKEN with issues: write and actions: read.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass

TITLE = "Nightly validation failed"
OTHER_NIGHTLIES = (
    "allocator-benchmark.yml",
    "benchmark-stats.yml",
    "cross-ship.yml",
    "linker-artifacts.yml",
    "linker-modes.yml",
    "linux-linker-competition.yml",
    "sanitizers.yml",
    "scale-gate-linux.yml",
    "selfhost-linux.yml",
    "stress.yml",
)
PASSING = frozenset({"success", "skipped"})


@dataclass(frozen=True)
class Outcome:
    """A job or run that has finished."""

    label: str
    conclusion: str

    def failed(self) -> bool:
        return self.conclusion not in PASSING


def parse_needs(needs: str) -> tuple[Outcome, ...]:  # pyrighter: edge
    """This run's jobs, from `toJSON(needs)`."""
    return tuple(
        Outcome(f"release.yml job `{name}`", str(job.get("result")))
        for name, job in sorted(json.loads(needs).items())
    )


def parse_runs(workflow: str, runs: str) -> tuple[Outcome, ...]:  # pyrighter: edge
    """`gh run list --json=conclusion,url` output for `workflow`."""
    return tuple(
        Outcome(f"{workflow} ({run['url']})", str(run["conclusion"]))
        for run in json.loads(runs)
    )


def parse_open_issue(issues: str) -> int | None:  # pyrighter: edge
    """Number of the open issue this script owns, if there is one."""
    for issue in json.loads(issues):
        if issue["title"] == TITLE:
            return int(issue["number"])
    return None


def failures(outcomes: Sequence[Outcome]) -> list[str]:
    return [f"{o.label}: {o.conclusion}" for o in outcomes if o.failed()]


def _gh(args: Sequence[str]) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True
    ).stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--needs", required=True)
    args = parser.parse_args(argv)
    found = failures(parse_needs(args.needs))
    for workflow in OTHER_NIGHTLIES:
        runs = _gh(
            [
                "run",
                "list",
                f"--workflow={workflow}",
                "--event=schedule",
                "--status=completed",
                "--limit=1",
                "--json=conclusion,url",
            ]
        )
        found += failures(parse_runs(workflow, runs))
    if not found:
        print("nightly: nothing failed")
        return 0
    lines = "\n".join(f"- {failure}" for failure in found)
    body = f"{lines}\n\nReported by the nightly dry run in release.yml."
    existing = parse_open_issue(
        _gh(
            [
                "issue",
                "list",
                "--state=open",
                f"--search={TITLE} in:title",
                "--json=number,title",
            ]
        )
    )
    if existing is None:
        print(_gh(["issue", "create", f"--title={TITLE}", f"--body={body}"]))
    else:
        print(_gh(["issue", "comment", str(existing), f"--body={body}"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
