#!/usr/bin/env python3
# pyright: strict
"""Stage-1 typed planner for `.github/workflows/corpus.yml` (`GEN-043`)."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict


class CorpusPlanWire(TypedDict):
    """Wire JSON schema emitted by `corpus_plan.py`."""

    should_publish: bool


@dataclass(frozen=True)
class CorpusPlan:
    """Typed execution plan consumed downstream by `corpus.yml`."""

    should_publish: bool

    def to_wire(self) -> CorpusPlanWire:
        return {"should_publish": self.should_publish}


def compute_corpus_plan(*, ref: str, default_branch: str) -> CorpusPlan:
    """Decide whether `corpus.yml` should publish results to `benchmark-stats`."""
    return CorpusPlan(
        should_publish=bool(default_branch) and ref == f"refs/heads/{default_branch}",
    )


def _write_github_output(output_path: Path, payload: str) -> None:
    with output_path.open("a", encoding="utf-8") as handle:
        handle.write(f"plan={payload}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--default-branch", required=True)
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    plan = compute_corpus_plan(
        ref=args.ref,
        default_branch=args.default_branch,
    )
    payload = json.dumps(plan.to_wire(), separators=(",", ":"), sort_keys=True)
    if args.github_output is not None:
        _write_github_output(args.github_output, payload)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
