#!/usr/bin/env python3
# pyright: strict
"""Stage-1 typed planner for `.github/workflows/release.yml` (`GEN-043`)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypedDict, cast

import tomllib


class ReleaseEvent(Enum):
    """GitHub Actions trigger events for `release.yml`."""

    PUSH = "push"
    PULL_REQUEST = "pull_request"
    WORKFLOW_DISPATCH = "workflow_dispatch"
    SCHEDULE = "schedule"
    OTHER = "other"


class RefType(Enum):
    """GitHub Actions `github.ref_type` values."""

    TAG = "tag"
    BRANCH = "branch"
    OTHER = "other"


def parse_release_event(raw: str) -> ReleaseEvent:
    """Parse `github.event_name` into `ReleaseEvent`."""
    try:
        return ReleaseEvent(raw.strip())
    except ValueError:
        return ReleaseEvent.OTHER


def parse_ref_type(raw: str) -> RefType:
    """Parse `github.ref_type` into `RefType`."""
    try:
        return RefType(raw.strip())
    except ValueError:
        return RefType.OTHER


class ReleasePlanWire(TypedDict):
    """Wire JSON schema emitted by `release_plan.py`."""

    version: str
    tag: str
    checkout_ref: str
    dry_run: bool
    sign: bool


@dataclass(frozen=True)
class ReleasePlan:
    """Typed execution plan consumed downstream by `release.yml`."""

    version: str
    tag: str
    checkout_ref: str
    dry_run: bool
    sign: bool

    def to_wire(self) -> ReleasePlanWire:
        return {
            "version": self.version,
            "tag": self.tag,
            "checkout_ref": self.checkout_ref,
            "dry_run": self.dry_run,
            "sign": self.sign,
        }


def parse_workspace_version(cargo_toml: Path) -> str:
    """Parse `[workspace.package].version` from `Cargo.toml` at the TOML edge."""
    parsed = cast(
        dict[str, object], tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
    )
    workspace_raw = parsed.get("workspace")
    if not isinstance(workspace_raw, dict):
        raise ValueError("Cargo.toml is missing [workspace]")
    workspace = cast(dict[str, object], workspace_raw)
    package_raw = workspace.get("package")
    if not isinstance(package_raw, dict):
        raise ValueError("Cargo.toml is missing [workspace.package]")
    package = cast(dict[str, object], package_raw)
    version = package.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Cargo.toml [workspace.package].version must be a string")
    return version.strip()


def compute_release_plan(
    *,
    cargo_version: str,
    event_name: str,
    ref_name: str,
    ref_type: str,
    sha: str,
    input_tag: str = "",
    input_dry_run: str = "",
    tag_exists_locally: bool = False,
) -> ReleasePlan:
    """Resolve version, tag, checkout ref, dry-run, and signing mode for `release.yml`."""
    event = parse_release_event(event_name)
    parsed_ref_type = parse_ref_type(ref_type)

    if event is ReleaseEvent.PUSH and parsed_ref_type is RefType.TAG:
        tag = ref_name.strip()
        checkout_ref = tag
        dry_run = False
    else:
        tag = input_tag.strip() or f"v{cargo_version}"
        dry_run = input_dry_run.strip().lower() != "false"
        # The nightly validates main, so it builds its own commit; a manual
        # dispatch for an already-tagged version rebuilds that tag.
        if event is ReleaseEvent.WORKFLOW_DISPATCH and tag_exists_locally:
            checkout_ref = tag
        else:
            checkout_ref = sha

    normalized = tag.removeprefix("v")
    if normalized != cargo_version:
        raise ValueError(
            f"Tag {tag} does not match [workspace.package].version "
            f"({cargo_version}) in Cargo.toml"
        )

    # Authenticode signing needs an OIDC subject Azure Artifact Signing trusts
    # (refs/heads/main, tags, environments). A pull_request run's subject is not
    # one of those (and fork PRs get no secrets), so a PR validates the unsigned
    # pipeline, and so does the nightly dry run, which publishes nothing; every
    # other run signs or fails.
    sign = event not in (ReleaseEvent.PULL_REQUEST, ReleaseEvent.SCHEDULE)

    return ReleasePlan(
        version=cargo_version,
        tag=tag,
        checkout_ref=checkout_ref,
        dry_run=dry_run,
        sign=sign,
    )


def _git_tag_exists(tag: str) -> bool:
    result = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def _write_github_output(output_path: Path, payload: str) -> None:
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"plan={payload}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cargo-toml", type=Path, default=Path("Cargo.toml"))
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--ref-name", default="")
    parser.add_argument("--ref-type", default="")
    parser.add_argument("--sha", required=True)
    parser.add_argument("--input-tag", default="")
    parser.add_argument("--input-dry-run", default="")
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    version = parse_workspace_version(args.cargo_toml)
    event = parse_release_event(args.event_name)
    parsed_ref_type = parse_ref_type(args.ref_type)
    is_tag_push = event is ReleaseEvent.PUSH and parsed_ref_type is RefType.TAG
    candidate_tag = (
        args.ref_name.strip()
        if is_tag_push
        else (args.input_tag.strip() or f"v{version}")
    )
    tag_exists = event is ReleaseEvent.WORKFLOW_DISPATCH and _git_tag_exists(
        candidate_tag
    )
    try:
        plan = compute_release_plan(
            cargo_version=version,
            event_name=args.event_name,
            ref_name=args.ref_name,
            ref_type=args.ref_type,
            sha=args.sha,
            input_tag=args.input_tag,
            input_dry_run=args.input_dry_run,
            tag_exists_locally=tag_exists,
        )
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1

    payload = json.dumps(plan.to_wire(), separators=(",", ":"), sort_keys=True)
    if args.github_output is not None:
        _write_github_output(args.github_output, payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
