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
    SCHEDULE = "schedule"
    OTHER = "other"


def parse_ci_event(raw: str) -> CiEvent:
    """Parse a raw `github.event_name` value into a typed `CiEvent`."""
    try:
        return CiEvent(raw.strip())
    except ValueError:
        return CiEvent.OTHER


class LegKind(Enum):
    """Which `phase1-native` steps a leg runs."""

    LINUX_GNU = "linux-gnu"
    WINDOWS_GNU = "windows-gnu"


class Phase1LegWire(TypedDict, total=False):
    """One `phase1-native` matrix entry."""

    name: str
    kind: str
    os: str
    target: str
    arch: str
    musl_target: str
    ubuntu_archive: str


@dataclass(frozen=True)
class Phase1Leg:
    """A native build-and-test leg; `musl_target` and `ubuntu_archive` are Linux only."""

    name: str
    kind: LegKind
    os: str
    target: str
    arch: str
    musl_target: str = ""
    ubuntu_archive: str = ""

    def to_wire(self) -> Phase1LegWire:
        wire: Phase1LegWire = {
            "name": self.name,
            "kind": self.kind.value,
            "os": self.os,
            "target": self.target,
            "arch": self.arch,
        }
        if self.musl_target:
            wire["musl_target"] = self.musl_target
        if self.ubuntu_archive:
            wire["ubuntu_archive"] = self.ubuntu_archive
        return wire


# The only native leg of a pull request, merge queue or branch push: reld is a
# linker, so its ELF output is proved by running it, not by lint.
LINUX_X64_LEG = Phase1Leg(
    name="linux-gnu x86_64",
    kind=LegKind.LINUX_GNU,
    os="ubuntu-24.04",
    target="x86_64-unknown-linux-gnu",
    arch="x86_64",
    musl_target="x86_64-unknown-linux-musl",
    ubuntu_archive="https://archive.ubuntu.com/ubuntu/",
)
# Nightly and release only (GEN-047). arm64 packages are published on Ubuntu's
# ports archive, not on archive.ubuntu.com.
NIGHTLY_LEGS = (
    Phase1Leg(
        name="linux-gnu aarch64",
        kind=LegKind.LINUX_GNU,
        os="ubuntu-24.04-arm",
        target="aarch64-unknown-linux-gnu",
        arch="aarch64",
        musl_target="aarch64-unknown-linux-musl",
        ubuntu_archive="https://ports.ubuntu.com/ubuntu-ports/",
    ),
    Phase1Leg(
        name="windows-gnu x86_64",
        kind=LegKind.WINDOWS_GNU,
        os="windows-2025",
        target="x86_64-pc-windows-gnu",
        arch="x86_64",
    ),
)

# Job display names that must have run and succeeded; `CI summary` checks them.
REQUIRED_JOBS = (
    "CI mode",
    "Python",
    "Phase 1 / linux-gnu x86_64",
)
NATIVE_REQUIRED_JOBS = (
    "Dylint unit and UI tests",
    "Phase 1 / linux-gnu aarch64",
    "Phase 1 / windows-gnu x86_64",
    "Phase 1 cross build (linux -> windows-msvc)",
    "Phase 1 cross build (linux -> macos-arm64)",
    "Phase 1 / windows-msvc x86_64",
    "Phase 1 / macos arm64",
    "Cross release (linux -> x86_64-pc-windows-gnu)",
)


class CiPlanWire(TypedDict):
    """Wire JSON schema emitted by `ci_plan.py`."""

    run_reuse_decision: bool
    run_cache_janitor: bool
    run_native_matrix: bool
    phase1_matrix: list[Phase1LegWire]
    required_jobs: list[str]
    save_cache: bool
    cache_key_pr: str


@dataclass(frozen=True)
class CiPlan:
    """Typed execution plan consumed downstream by `ci.yml`."""

    run_reuse_decision: bool
    run_cache_janitor: bool
    run_native_matrix: bool
    phase1_matrix: tuple[Phase1Leg, ...]
    required_jobs: tuple[str, ...]
    save_cache: bool
    cache_key_pr: str

    def to_wire(self) -> CiPlanWire:
        return {
            "run_reuse_decision": self.run_reuse_decision,
            "run_cache_janitor": self.run_cache_janitor,
            "run_native_matrix": self.run_native_matrix,
            "phase1_matrix": [leg.to_wire() for leg in self.phase1_matrix],
            "required_jobs": list(self.required_jobs),
            "save_cache": self.save_cache,
            "cache_key_pr": self.cache_key_pr,
        }


def compute_ci_plan(
    *,
    event_name: str,
    ref: str,
    full_matrix: bool = False,
    pr_number: int | None = None,
) -> CiPlan:
    """Compute downstream gating flags for `ci.yml` from raw GitHub event context."""
    event = parse_ci_event(event_name)
    # `full_matrix` is set by release.yml, which calls ci.yml for the exact
    # commit it releases; `github.event_name` is then the caller's event.
    native = full_matrix or event in (CiEvent.WORKFLOW_DISPATCH, CiEvent.SCHEDULE)
    return CiPlan(
        run_native_matrix=native,
        phase1_matrix=(LINUX_X64_LEG, *NIGHTLY_LEGS) if native else (LINUX_X64_LEG,),
        required_jobs=REQUIRED_JOBS + (NATIVE_REQUIRED_JOBS if native else ()),
        run_reuse_decision=event is CiEvent.PUSH and ref == "refs/heads/main",
        run_cache_janitor=event is not CiEvent.PULL_REQUEST and not full_matrix,
        # ci.toml: main is the only cache writer.
        save_cache=ref == "refs/heads/main",
        cache_key_pr=f"pr-{pr_number}" if pr_number is not None else "",
    )


def _write_github_output(output_path: Path, payload: str) -> None:
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"plan={payload}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--full-matrix", default="")
    parser.add_argument("--pr-number", default="")
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    plan = compute_ci_plan(
        event_name=args.event_name,
        ref=args.ref,
        full_matrix=args.full_matrix == "true",
        pr_number=int(args.pr_number) if args.pr_number else None,
    )
    payload = json.dumps(plan.to_wire(), separators=(",", ":"), sort_keys=True)
    if args.github_output is not None:
        _write_github_output(args.github_output, payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
