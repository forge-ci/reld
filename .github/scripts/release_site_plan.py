#!/usr/bin/env python3
# pyright: strict
"""Stage-1 typed planner for `.github/workflows/release-site.yml` (`GEN-043`)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypedDict


class ReleaseSiteEvent(Enum):
    """GitHub Actions events relevant to `release-site.yml`."""

    WORKFLOW_DISPATCH = "workflow_dispatch"
    WORKFLOW_RUN = "workflow_run"
    PUSH = "push"
    OTHER = "other"


class WorkflowConclusion(Enum):
    """GitHub Actions `workflow_run.conclusion` outcomes."""

    SUCCESS = "success"
    OTHER = "other"


def parse_release_site_event(raw: str) -> ReleaseSiteEvent:
    """Parse a raw GitHub event string into `ReleaseSiteEvent`."""
    try:
        return ReleaseSiteEvent(raw.strip())
    except ValueError:
        return ReleaseSiteEvent.OTHER


def parse_workflow_conclusion(raw: str) -> WorkflowConclusion:
    """Parse a raw `workflow_run.conclusion` string into `WorkflowConclusion`."""
    try:
        return WorkflowConclusion(raw.strip())
    except ValueError:
        return WorkflowConclusion.OTHER


class ReleaseSitePlanWire(TypedDict):
    """Wire JSON schema emitted by `release_site_plan.py`."""

    should_build: bool


@dataclass(frozen=True)
class ReleaseSitePlan:
    """Typed execution plan consumed downstream by `release-site.yml`."""

    should_build: bool

    def to_wire(self) -> ReleaseSitePlanWire:
        return {"should_build": self.should_build}


def compute_release_site_plan(
    *,
    event_name: str,
    workflow_run_conclusion: str = "",
    workflow_run_event: str = "",
) -> ReleaseSitePlan:
    """Decide whether `release-site.yml` should rebuild and deploy the catalog."""
    event = parse_release_site_event(event_name)
    conclusion = parse_workflow_conclusion(workflow_run_conclusion)
    upstream_event = parse_release_site_event(workflow_run_event)
    should_build = event is ReleaseSiteEvent.WORKFLOW_DISPATCH or (
        conclusion is WorkflowConclusion.SUCCESS
        and upstream_event
        in {ReleaseSiteEvent.PUSH, ReleaseSiteEvent.WORKFLOW_DISPATCH}
    )
    return ReleaseSitePlan(should_build=should_build)


def _write_github_output(output_path: Path, payload: str) -> None:
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"plan={payload}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--workflow-run-conclusion", default="")
    parser.add_argument("--workflow-run-event", default="")
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    plan = compute_release_site_plan(
        event_name=args.event_name,
        workflow_run_conclusion=args.workflow_run_conclusion,
        workflow_run_event=args.workflow_run_event,
    )
    payload = json.dumps(plan.to_wire(), separators=(",", ":"), sort_keys=True)
    if args.github_output is not None:
        _write_github_output(args.github_output, payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
