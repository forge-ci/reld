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
from enum import Enum
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode
from urllib.request import urlopen

STATUS_URL = "https://signal.forge-ci.com/v1/pool"
STATUS_SCHEMA = "forge-ci.pool-status"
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


class PoolMode(Enum):
    """`vars.FORGE_POOL_MODE`."""

    HOSTED = "hosted"
    BY_STATUS = ""


def parse_mode(raw: str) -> PoolMode:  # pyrighter: edge
    """Any value but `hosted` leaves the choice to the status."""
    return PoolMode.HOSTED if raw == PoolMode.HOSTED.value else PoolMode.BY_STATUS


@dataclass(frozen=True)
class Lane:
    """One dispatcher lane. The age is None if the status does not give a valid one."""

    labels: frozenset[str]
    age_seconds: float | None
    draining: bool

    def available(self, wanted: frozenset[str]) -> bool | None:
        """Whether the lane can take the job, or None if that is not known."""
        if not wanted <= self.labels:
            return False
        if self.age_seconds is None:
            return None
        # A lane on another kind of hold can take the job once it frees up.
        return self.age_seconds <= DISPATCHER_MAX_AGE_SECONDS and not self.draining


def parse_labels(value: object) -> frozenset[str] | None:  # pyrighter: edge
    if not isinstance(value, list):
        return None
    items = cast("list[object]", value)
    labels = [item.casefold() for item in items if isinstance(item, str)]
    return frozenset(labels) if len(labels) == len(items) else None


def parse_wanted(labels: str) -> frozenset[str]:  # pyrighter: edge
    """`vars.FORGE_POOL_LABELS`."""
    wanted = parse_labels(json.loads(labels))
    if not wanted:
        raise ValueError("FORGE_POOL_LABELS must be a JSON array of labels")
    return wanted


def parse_lane(value: object) -> Lane | None:  # pyrighter: edge
    """One entry of `hosts`, or None if its labels are unreadable."""
    lane = cast("dict[str, Any]", value) if isinstance(value, dict) else {}
    labels = parse_labels(lane.get("labels"))
    if labels is None:
        return None
    age = lane.get("age_s")
    valid = isinstance(age, (int, float)) and not isinstance(age, bool) and age >= 0
    hold = lane.get("hold")
    reason = cast("dict[str, Any]", hold).get("reason") if hold else None
    return Lane(labels, age if valid else None, reason in DRAIN_REASONS)


def parse_lanes(  # pyrighter: edge
    text: str, org: str
) -> tuple[Lane | None, ...] | None:
    """The dispatcher lanes of an organization, or None if they are unknown."""
    document = json.loads(text)
    try:
        if (document["schema"], document["version"]) != (STATUS_SCHEMA, 1):
            return None
        entry = document["orgs"][org.casefold()]
        if entry["state"] != "ok":
            return None
        dispatcher = entry["dispatcher"]
        hosts: list[object] = [] if dispatcher is None else dispatcher["hosts"]
        return tuple(parse_lane(host) for host in hosts)
    except (AttributeError, KeyError, TypeError):
        return None


def pool_unavailable(
    lanes: tuple[Lane | None, ...] | None, wanted: frozenset[str]
) -> bool | None:
    """True if no lane can take the job, None if that is not known."""
    if lanes is None:
        return None
    answers = [lane.available(wanted) if lane else None for lane in lanes]
    if True in answers:
        return False
    return None if None in answers else True


def read_status(org: str) -> str:
    query = urlencode({"org": org.casefold()})
    with urlopen(f"{STATUS_URL}?{query}", timeout=STATUS_TIMEOUT) as response:
        return response.read().decode()


def decide(
    run: Run,
    labels: str,
    mode: str,
    read: Callable[[str], str] = read_status,
) -> bool | None:
    """True if the pool is unavailable, None if its status is unknown."""
    if not labels or parse_mode(mode) is PoolMode.HOSTED or not run.trusted():
        # `runs-on` already chooses a hosted runner in these cases.
        return False
    try:
        wanted = parse_wanted(labels)
        org = run.repo.split("/", 1)[0]
        return pool_unavailable(parse_lanes(read(org), org), wanted)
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
