#!/usr/bin/env python3
# pyright: strict
"""Stage-1 typed planner for `.github/workflows/auto-queue.yml` (`GEN-043`)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypedDict


class AutoQueueEvent(Enum):
    """GitHub Actions event names relevant to `auto-queue.yml`."""

    WORKFLOW_RUN = "workflow_run"
    WORKFLOW_DISPATCH = "workflow_dispatch"
    SCHEDULE = "schedule"
    PULL_REQUEST = "pull_request"
    OTHER = "other"


def parse_auto_queue_event(raw: str) -> AutoQueueEvent:
    """Parse a raw GitHub event string into a typed `AutoQueueEvent`."""
    try:
        return AutoQueueEvent(raw.strip())
    except ValueError:
        return AutoQueueEvent.OTHER


class AutoQueuePlanWire(TypedDict):
    """Wire JSON schema emitted by `auto_queue_plan.py`."""

    should_run: bool
    dry_run: bool
    pr_number: str


@dataclass(frozen=True)
class AutoQueuePlan:
    """Typed execution plan consumed downstream by `auto-queue.yml`."""

    should_run: bool
    dry_run: bool
    pr_number: str

    def to_wire(self) -> AutoQueuePlanWire:
        return {
            "should_run": self.should_run,
            "dry_run": self.dry_run,
            "pr_number": self.pr_number,
        }


def compute_auto_queue_plan(
    *,
    event_name: str,
    workflow_run_event: str = "",
    input_dry_run: str = "",
    input_pr: str = "",
    workflow_run_pr_number: str = "",
) -> AutoQueuePlan:
    """Compute auto-queue gating and parameters from raw GitHub event context."""
    event = parse_auto_queue_event(event_name)
    upstream_event = parse_auto_queue_event(workflow_run_event)
    should_run = (
        event is not AutoQueueEvent.WORKFLOW_RUN
        or upstream_event is AutoQueueEvent.PULL_REQUEST
    )
    dry_run = (
        event is AutoQueueEvent.WORKFLOW_DISPATCH
        and input_dry_run.strip().lower() == "true"
    )
    if event is AutoQueueEvent.WORKFLOW_DISPATCH:
        pr_number = input_pr.strip()
    elif event is AutoQueueEvent.WORKFLOW_RUN:
        pr_number = workflow_run_pr_number.strip()
    else:
        pr_number = ""
    return AutoQueuePlan(
        should_run=should_run,
        dry_run=dry_run,
        pr_number=pr_number,
    )


def _write_github_output(output_path: Path, payload: str) -> None:
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"plan={payload}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--workflow-run-event", default="")
    parser.add_argument("--input-dry-run", default="")
    parser.add_argument("--input-pr", default="")
    parser.add_argument("--workflow-run-pr-number", default="")
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    plan = compute_auto_queue_plan(
        event_name=args.event_name,
        workflow_run_event=args.workflow_run_event,
        input_dry_run=args.input_dry_run,
        input_pr=args.input_pr,
        workflow_run_pr_number=args.workflow_run_pr_number,
    )
    payload = json.dumps(plan.to_wire(), separators=(",", ":"), sort_keys=True)
    if args.github_output is not None:
        _write_github_output(args.github_output, payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
