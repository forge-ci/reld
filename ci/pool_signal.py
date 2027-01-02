# pyright: strict
"""Decide whether the self-hosted pool is unavailable for this run (soldr#4421).

The `pool` job of each workflow runs this and passes `pool-unavailable` on to
the `runs-on` of the other jobs. When the status is unknown the jobs stay on
the pool. Reading the status never fails the workflow.

The status check is the one in forge-ci/soldr's `.github/scripts/fleet_route.py`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlencode
from urllib.request import urlopen

STATUS_URL = "https://signal.forge-ci.com/v1/pool"
STATUS_TIMEOUT = 8
DRAIN_REASONS = frozenset({"drain", "drained", "draining"})
DISPATCHER_MAX_AGE_SECONDS = 180


@dataclass(frozen=True)
class Run:
    """The workflow run that wants to use the pool."""

    event: str
    repo: str
    head_repo: str

    def trusted(self) -> bool:
        """Code from a fork must not run on the self-hosted pool."""
        if self.event == "pull_request_target":
            return False
        if self.event in ("pull_request", "workflow_run"):
            return self.head_repo == self.repo
        return True


def _mapping(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _strings(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    items = cast("list[object]", value)
    strings = [item for item in items if isinstance(item, str)]
    return strings if len(strings) == len(items) else None


def dispatcher_hosts(status: object, org: str) -> list[object] | None:
    """The dispatcher lanes of an organization, or None if they are unknown."""
    document = _mapping(status)
    if (document.get("schema"), document.get("version")) != (
        "forge-ci.pool-status",
        1,
    ):
        return None
    entry = _mapping(_mapping(document.get("orgs")).get(org.casefold()))
    if entry.get("state") != "ok":
        return None
    if "dispatcher" in entry and entry["dispatcher"] is None:
        return []
    hosts = _mapping(entry.get("dispatcher")).get("hosts")
    return cast("list[object]", hosts) if isinstance(hosts, list) else None


def host_available(host: object, wanted: frozenset[str]) -> bool | None:
    """Whether a lane can take the job, or None if its status is unreadable."""
    lane = _mapping(host)
    labels = _strings(lane.get("labels"))
    if labels is None:
        return None
    if not wanted.issubset(label.casefold() for label in labels):
        return False
    age = lane.get("age_s")
    if not isinstance(age, (int, float)) or isinstance(age, bool) or age < 0:
        return None
    if age > DISPATCHER_MAX_AGE_SECONDS:
        return False
    # A lane on a temporary hold can still take the job once it frees up.
    return _mapping(lane.get("hold")).get("reason") not in DRAIN_REASONS


def pool_unavailable(status: object, org: str, labels: list[str]) -> bool | None:
    """True if no lane can take the job, None if that is not known."""
    hosts = dispatcher_hosts(status, org)
    if hosts is None:
        return None
    wanted = frozenset(label.casefold() for label in labels)
    lanes = [host_available(host, wanted) for host in hosts]
    if True in lanes:
        return False
    return None if None in lanes else True


def read_status(org: str) -> object:
    query = urlencode({"org": org.casefold()})
    with urlopen(f"{STATUS_URL}?{query}", timeout=STATUS_TIMEOUT) as response:
        return json.load(response)


def decide(
    run: Run,
    labels: str,
    mode: str,
    read: Callable[[str], object] = read_status,
) -> bool | None:
    """True if the pool is unavailable, None if its status is unknown."""
    if not labels or mode == "hosted" or not run.trusted():
        # `runs-on` already chooses a hosted runner in these cases.
        return False
    try:
        wanted = _strings(json.loads(labels))
        if not wanted:
            raise ValueError("FORGE_POOL_LABELS must be a JSON array of labels")
        org = run.repo.split("/", 1)[0]
        return pool_unavailable(read(org), org, wanted)
    except (OSError, ValueError) as error:
        print(f"::warning title=fleet::{error}")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", default="", help="vars.FORGE_POOL_LABELS")
    parser.add_argument("--mode", default="", help="vars.FORGE_POOL_MODE")
    parser.add_argument("--event", required=True)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--head-repo", default="", help="repository of the change")
    parser.add_argument("--github-output", type=Path, required=True)
    args = parser.parse_args(argv)

    run = Run(event=args.event, repo=args.repo, head_repo=args.head_repo)
    unavailable = decide(run, args.labels, args.mode)
    if unavailable is None:
        print("::warning title=fleet::Pool status unknown; jobs queue on the pool")
    with args.github_output.open("a", encoding="utf-8") as handle:
        handle.write(f"pool-unavailable={str(unavailable is True).lower()}\n")
    print(f"pool-unavailable={unavailable is True}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
