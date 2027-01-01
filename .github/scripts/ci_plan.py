#!/usr/bin/env python3
# pyright: strict
"""Stage-1 typed planner for `.github/workflows/ci.yml` (`GEN-043`)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypedDict


class CiEvent(Enum):
    """Supported GitHub Actions trigger events for `ci.yml`."""

    PUSH = "push"
    PULL_REQUEST = "pull_request"
    MERGE_GROUP = "merge_group"
    WORKFLOW_DISPATCH = "workflow_dispatch"
    OTHER = "other"


def parse_ci_event(raw: str) -> CiEvent:
    """Parse a raw `github.event_name` value into a typed `CiEvent`."""
    try:
        return CiEvent(raw.strip())
    except ValueError:
        return CiEvent.OTHER


class CiPlanWire(TypedDict):
    """Wire JSON schema emitted by `ci_plan.py`."""

    run_reuse_decision: bool
    run_cache_janitor: bool


@dataclass(frozen=True)
class CiPlan:
    """Typed execution plan consumed downstream by `ci.yml`."""

    run_reuse_decision: bool
    run_cache_janitor: bool

    def to_wire(self) -> CiPlanWire:
        return {
            "run_reuse_decision": self.run_reuse_decision,
            "run_cache_janitor": self.run_cache_janitor,
        }


def compute_ci_plan(*, event_name: str, ref: str) -> CiPlan:
    """Compute downstream gating flags for `ci.yml` from raw GitHub event context."""
    event = parse_ci_event(event_name)
    return CiPlan(
        run_reuse_decision=event is CiEvent.PUSH and ref == "refs/heads/main",
        run_cache_janitor=event is not CiEvent.PULL_REQUEST,
    )


def _write_github_output(output_path: Path, payload: str) -> None:
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"plan={payload}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    plan = compute_ci_plan(event_name=args.event_name, ref=args.ref)
    payload = json.dumps(plan.to_wire(), separators=(",", ":"), sort_keys=True)
    if args.github_output is not None:
        _write_github_output(args.github_output, payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
