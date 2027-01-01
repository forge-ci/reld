#!/usr/bin/env python3
# pyright: strict
"""Stage-1 typed planner for `.github/workflows/benchmark-stats.yml` (`GEN-043`)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypedDict


class BenchmarkEvent(Enum):
    """GitHub Actions trigger events for `benchmark-stats.yml`."""

    SCHEDULE = "schedule"
    PUSH = "push"
    WORKFLOW_DISPATCH = "workflow_dispatch"
    OTHER = "other"


class PlatformScope(Enum):
    """Requested platform matrix scope."""

    LINUX = "linux"
    WINDOWS = "windows"
    MACOS = "macos"
    ALL = "all"


class JobResult(Enum):
    """GitHub Actions `needs.<job>.result` outcomes."""

    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    OTHER = "other"


def parse_benchmark_event(raw: str) -> BenchmarkEvent:
    """Parse `github.event_name` into `BenchmarkEvent`."""
    try:
        return BenchmarkEvent(raw.strip())
    except ValueError:
        return BenchmarkEvent.OTHER


def parse_platform_scope(raw: str) -> PlatformScope | None:
    """Parse `inputs.platforms` into `PlatformScope` (or `None` when unset)."""
    try:
        return PlatformScope(raw.strip())
    except ValueError:
        return None


def parse_job_result(raw: str) -> JobResult:
    """Parse `needs.<job>.result` into `JobResult`."""
    try:
        return JobResult(raw.strip())
    except ValueError:
        return JobResult.OTHER


class CrossDriverWire(TypedDict):
    """Wire JSON schema for one cross-built driver matrix leg."""

    name: str
    target: str
    bin: str
    artifact: str
    executable: str


@dataclass(frozen=True)
class CrossDriverEntry:
    """One cross-built front-door driver matrix leg."""

    name: str
    target: str
    bin: str
    artifact: str
    executable: str

    def to_wire(self) -> CrossDriverWire:
        return {
            "name": self.name,
            "target": self.target,
            "bin": self.bin,
            "artifact": self.artifact,
            "executable": self.executable,
        }


WINDOWS_DRIVER = CrossDriverEntry(
    name="windows-msvc",
    target="x86_64-pc-windows-msvc",
    bin="reld-link",
    artifact="benchmark-driver-windows-msvc",
    executable="reld-link.exe",
)
MACOS_DRIVER = CrossDriverEntry(
    name="macos-arm64",
    target="aarch64-apple-darwin",
    bin="reld",
    artifact="benchmark-driver-macos-arm64",
    executable="ld64.reld",
)

LINUX_TARGET = "x86_64-linux"
WINDOWS_TARGET = "x86_64-pc-windows-msvc"
MACOS_TARGET = "aarch64-apple-darwin"


class BenchmarkPlanWire(TypedDict):
    """Wire JSON schema emitted by `benchmark_plan.py plan`."""

    run_cross_build: bool
    cross_drivers: list[CrossDriverWire]
    run_benchmark: bool
    benchmark_targets: list[str]
    run_aggregate: bool
    is_default_branch: bool
    run_freshness: bool


@dataclass(frozen=True)
class BenchmarkPlan:
    """Typed execution plan consumed downstream by `benchmark-stats.yml`."""

    run_cross_build: bool
    cross_drivers: tuple[CrossDriverEntry, ...]
    run_benchmark: bool
    benchmark_targets: tuple[str, ...]
    run_aggregate: bool
    is_default_branch: bool
    run_freshness: bool

    def to_wire(self) -> BenchmarkPlanWire:
        return {
            "run_cross_build": self.run_cross_build,
            "cross_drivers": [driver.to_wire() for driver in self.cross_drivers],
            "run_benchmark": self.run_benchmark,
            "benchmark_targets": list(self.benchmark_targets),
            "run_aggregate": self.run_aggregate,
            "is_default_branch": self.is_default_branch,
            "run_freshness": self.run_freshness,
        }


class AggregateGatePlanWire(TypedDict):
    """Wire JSON schema emitted by `benchmark_plan.py aggregate-gate`."""

    run_aggregate: bool


@dataclass(frozen=True)
class AggregateGatePlan:
    """Stage-2 gate verdict controlling `aggregate` after `benchmark`."""

    run_aggregate: bool

    def to_wire(self) -> AggregateGatePlanWire:
        return {"run_aggregate": self.run_aggregate}


def compute_benchmark_plan(
    *,
    event_name: str,
    ref: str,
    ref_name: str,
    default_branch: str,
    platforms_input: str = "",
) -> BenchmarkPlan:
    """Compute matrix legs and gating flags for `benchmark-stats.yml`."""
    event = parse_benchmark_event(event_name)
    scope = parse_platform_scope(platforms_input)
    is_schedule = event is BenchmarkEvent.SCHEDULE
    is_all = (
        is_schedule or scope is PlatformScope.ALL or ref_name.startswith("perf/all/")
    )
    is_windows = not is_all and (
        scope is PlatformScope.WINDOWS or ref_name.startswith("perf/windows/")
    )
    is_macos = not is_all and (
        scope is PlatformScope.MACOS or ref_name.startswith("perf/macos/")
    )

    if is_all:
        cross_drivers: tuple[CrossDriverEntry, ...] = (
            WINDOWS_DRIVER,
            MACOS_DRIVER,
        )
        benchmark_targets: tuple[str, ...] = (
            LINUX_TARGET,
            WINDOWS_TARGET,
            MACOS_TARGET,
        )
    elif is_windows:
        cross_drivers = (WINDOWS_DRIVER,)
        benchmark_targets = (WINDOWS_TARGET,)
    elif is_macos:
        cross_drivers = (MACOS_DRIVER,)
        benchmark_targets = (MACOS_TARGET,)
    else:
        cross_drivers = ()
        benchmark_targets = (LINUX_TARGET,)

    is_default_branch = bool(default_branch) and (ref == f"refs/heads/{default_branch}")
    run_freshness = is_schedule or (is_all and is_default_branch)

    return BenchmarkPlan(
        run_cross_build=bool(cross_drivers),
        cross_drivers=cross_drivers,
        run_benchmark=True,
        benchmark_targets=benchmark_targets,
        run_aggregate=is_all,
        is_default_branch=is_default_branch,
        run_freshness=run_freshness,
    )


def compute_aggregate_gate_plan(
    *,
    run_aggregate_requested: bool,
    benchmark_result: str,
) -> AggregateGatePlan:
    """Decide whether `aggregate` may run after `benchmark` completes."""
    result = parse_job_result(benchmark_result)
    return AggregateGatePlan(
        run_aggregate=run_aggregate_requested and result is JobResult.SUCCESS,
    )


def _write_github_output(output_path: Path, payload: str) -> None:
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"plan={payload}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Compute BenchmarkPlan")
    p_plan.add_argument("--event-name", required=True)
    p_plan.add_argument("--ref", required=True)
    p_plan.add_argument("--ref-name", required=True)
    p_plan.add_argument("--default-branch", required=True)
    p_plan.add_argument("--platforms", default="")
    p_plan.add_argument("--github-output", type=Path, default=None)

    p_gate = sub.add_parser("aggregate-gate", help="Compute AggregateGatePlan")
    p_gate.add_argument("--run-aggregate", required=True)
    p_gate.add_argument("--benchmark-result", required=True)
    p_gate.add_argument("--github-output", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.command == "plan":
        plan_wire: BenchmarkPlanWire | AggregateGatePlanWire = compute_benchmark_plan(
            event_name=args.event_name,
            ref=args.ref,
            ref_name=args.ref_name,
            default_branch=args.default_branch,
            platforms_input=args.platforms,
        ).to_wire()
    else:
        plan_wire = compute_aggregate_gate_plan(
            run_aggregate_requested=args.run_aggregate.strip().lower() == "true",
            benchmark_result=args.benchmark_result.strip(),
        ).to_wire()

    payload = json.dumps(plan_wire, separators=(",", ":"), sort_keys=True)
    if args.github_output is not None:
        _write_github_output(args.github_output, payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
