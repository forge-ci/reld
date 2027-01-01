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

TITLE = "Nightly validation failed"
OTHER_NIGHTLIES = (
    "allocator-benchmark.yml",
    "scale-gate-linux.yml",
    "selfhost-linux.yml",
)
PASSING = frozenset({"success", "skipped"})


def failed_needs(needs: str) -> list[str]:
    """Names of this run's jobs that did not pass."""
    return sorted(
        f"release.yml job `{name}`: {job.get('result')}"
        for name, job in json.loads(needs).items()
        if job.get("result") not in PASSING
    )


def failed_run(workflow: str, runs: str) -> list[str]:
    """The latest completed scheduled run of `workflow`, if it did not pass."""
    return [
        f"{workflow}: {run['conclusion']} ({run['url']})"
        for run in json.loads(runs)[:1]
        if run["conclusion"] not in PASSING
    ]


def _gh(args: Sequence[str]) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True
    ).stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--needs", required=True)
    args = parser.parse_args(argv)
    failures = failed_needs(args.needs)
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
        failures += failed_run(workflow, runs)
    if not failures:
        print("nightly: nothing failed")
        return 0
    body = "\n".join(f"- {failure}" for failure in failures)
    body = f"{body}\n\nReported by {TITLE.lower()} check in release.yml."
    found = json.loads(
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
    existing = [issue["number"] for issue in found if issue["title"] == TITLE]
    if existing:
        print(_gh(["issue", "comment", str(existing[0]), f"--body={body}"]))
    else:
        print(_gh(["issue", "create", f"--title={TITLE}", f"--body={body}"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
