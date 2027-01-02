#!/usr/bin/env python3
# pyright: strict
"""Put eligible PRs into the `main` merge queue (`docs/auto-queue.md`).

Used by `.github/workflows/auto-queue.yml`. Also runs locally with `gh` auth:

    .github/scripts/auto_queue.py --repo forge-ci/reld --dry-run true [--pr 123]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, cast

BASE = "main"
REQUIRED_CHECK = "CI summary"
TRUSTED_ACTORS = (
    "zackees",
    "github-actions[bot]",
    "github-actions",
    "app/github-actions",
)
OPT_OUT_LABELS = frozenset({"do-not-merge", "hold", "wip", "ci-full", "draft"})
FAILED = frozenset(
    {
        "FAILURE",
        "CANCELLED",
        "TIMED_OUT",
        "ERROR",
        "ACTION_REQUIRED",
        "STARTUP_FAILURE",
    }
)
ELIGIBLE = "eligible"
MERGEABLE_UNKNOWN = "skip:mergeable-unknown"
RECHECK_SECONDS = 10
GH_TIMEOUT = 120
ALREADY_QUEUED = re.compile(r"already (in|queued|added)", re.IGNORECASE)
IN_QUEUE = re.compile(r"already (in|queued|added)|merge queue", re.IGNORECASE)

PR_FIELDS = """
  id number state isDraft baseRefName mergeable isInMergeQueue
  autoMergeRequest { mergeMethod }
  author { login }
  labels(first: 50) { nodes { name } }
  commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) {
    nodes {
      __typename
      ... on CheckRun { name conclusion status }
      ... on StatusContext { context state }
    } } } } } }"""
ONE_PR = f"""
query($owner:String!,$name:String!,$number:Int!){{
  repository(owner:$owner,name:$name){{ pullRequest(number:$number){{ {PR_FIELDS} }} }} }}"""
OPEN_PRS = f"""
query($owner:String!,$name:String!,$endCursor:String){{
  repository(owner:$owner,name:$name){{
    pullRequests(states: OPEN, baseRefName: "{BASE}", first: 50, after: $endCursor){{
      nodes {{ {PR_FIELDS} }} pageInfo {{ hasNextPage endCursor }} }} }} }}"""
ENQUEUE = """
mutation($id:ID!){
  enqueuePullRequest(input:{pullRequestId:$id}){ mergeQueueEntry { position } } }"""


class PrState(Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    MERGED = "MERGED"


@dataclass(frozen=True)
class PullRequest:
    """The fields of one PR that decide whether it may be queued."""

    node_id: str
    number: int
    state: PrState
    draft: bool
    base: str
    mergeable: str
    queued: bool
    auto_merge: str | None
    author: str
    labels: tuple[str, ...]
    required_check: tuple[str, ...]


@dataclass(frozen=True)
class GhResult:
    ok: bool
    output: str


Gh = Callable[[Sequence[str]], GhResult]


def run_gh(args: Sequence[str]) -> GhResult:
    result = subprocess.run(
        ["gh", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=GH_TIMEOUT,
        check=False,
    )
    return GhResult(result.returncode == 0, result.stdout.strip())


def parse_pr(raw: dict[str, Any]) -> PullRequest:
    """Turn one GraphQL `pullRequest` node into a `PullRequest`."""
    checks: list[str] = []
    for commit in raw["commits"]["nodes"]:
        rollup = commit["commit"]["statusCheckRollup"]
        for node in rollup["contexts"]["nodes"] if rollup else ():
            if (node.get("name") or node.get("context")) == REQUIRED_CHECK:
                state = node.get("conclusion") or node.get("state")
                checks.append((state or node.get("status") or "PENDING").upper())
    auto_merge = raw["autoMergeRequest"]
    author = raw["author"]
    return PullRequest(
        node_id=raw["id"],
        number=raw["number"],
        state=PrState(raw["state"]),
        draft=raw["isDraft"],
        base=raw["baseRefName"],
        mergeable=raw["mergeable"],
        queued=raw["isInMergeQueue"],
        auto_merge=auto_merge["mergeMethod"] if auto_merge else None,
        # GitHub returns no author for a deleted account.
        author=author["login"] if author else "ghost",
        labels=tuple(label["name"].lower() for label in raw["labels"]["nodes"]),
        required_check=tuple(checks),
    )


def parse_prs(lines: str) -> list[PullRequest]:  # pyrighter: edge
    """One PR per line, as `gh --jq` prints them. A missing PR is `null`."""
    nodes = (json.loads(line) for line in lines.splitlines() if line)
    return [parse_pr(cast("dict[str, Any]", node)) for node in nodes if node]


def block_reason(pr: PullRequest, trusted: frozenset[str]) -> str | None:
    """Why this open PR must stay out of the queue, if it must."""
    blocking = [label for label in pr.labels if label in OPT_OUT_LABELS]
    rules = (
        (pr.base != BASE, f"base-{pr.base}"),
        (pr.draft, "draft"),
        (pr.author not in trusted, f"untrusted-author-{pr.author}"),
        (bool(blocking), f"label-{','.join(blocking)}"),
        (pr.mergeable != "MERGEABLE", f"mergeable-{pr.mergeable.lower()}"),
        (
            not FAILED.isdisjoint(pr.required_check),
            f"ci-summary-{','.join(pr.required_check).lower()}",
        ),
    )
    return next((reason for blocked, reason in rules if blocked), None)


def decide(pr: PullRequest, trusted: frozenset[str]) -> str:
    if pr.state is not PrState.OPEN:
        return "skip:not-open"
    if pr.queued:
        return "queued-already"
    if pr.auto_merge is not None:
        return f"queued-already:auto-merge-{pr.auto_merge.lower()}"
    reason = block_reason(pr, trusted)
    return ELIGIBLE if reason is None else f"skip:{reason}"


class AutoQueue:
    """Reads PRs of one repository and queues the eligible ones."""

    def __init__(
        self,
        repo: str,
        trusted: frozenset[str],
        *,
        dry_run: bool,
        gh: Gh = run_gh,
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        self.repo = repo
        self.trusted = trusted
        self.dry_run = dry_run
        self.gh = gh
        self.pause = pause

    def query(self, query: str, selector: str, *extra: str) -> list[PullRequest]:
        owner, name = self.repo.split("/", 1)
        fields = ["-F", f"owner={owner}", "-F", f"name={name}", *extra]
        args = ["api", "graphql", *fields, "-f", f"query={query}", "--jq", selector]
        result = self.gh(args)
        if not result.ok:
            raise RuntimeError(f"could not read pull requests: {result.output}")
        return parse_prs(result.output)

    def one(self, number: int) -> list[PullRequest]:
        selector = ".data.repository.pullRequest"
        return self.query(ONE_PR, selector, "-F", f"number={number}")

    def sweep(self) -> list[PullRequest]:
        selector = ".data.repository.pullRequests.nodes[]"
        return self.query(OPEN_PRS, selector, "--paginate")

    def enqueue(self, pr: PullRequest) -> bool:
        """Queue a PR. One that is queued already counts as success."""
        mutation = ["-f", f"id={pr.node_id}", "-f", f"query={ENQUEUE}"]
        result = self.gh(["api", "graphql", *mutation])
        print(f"  enqueue {'ok' if result.ok else 'rejected'}: {result.output}")
        if result.ok or ALREADY_QUEUED.search(result.output):
            return True
        # GitHub rejects the mutation while the required check has not reported.
        # Auto-merge then adds the PR to the queue once that check passes.
        merge = ["pr", "merge", str(pr.number), "--repo", self.repo]
        result = self.gh([*merge, "--auto", "--merge"])
        print(f"  auto-merge {'ok' if result.ok else 'failed'}: {result.output}")
        return result.ok or IN_QUEUE.search(result.output) is not None

    def handle(self, pr: PullRequest) -> str:
        """Decide about one PR, act on it, and return the decision."""
        decision = decide(pr, self.trusted)
        if decision == MERGEABLE_UNKNOWN:
            # GitHub works out mergeability in the background; ask once more.
            self.pause(RECHECK_SECONDS)
            pr = next(iter(self.one(pr.number)), pr)
            decision = decide(pr, self.trusted)
        if decision != ELIGIBLE:
            return decision
        if self.dry_run:
            return "would-enqueue"
        return "enqueued" if self.enqueue(pr) else "error:enqueue-failed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--dry-run", choices=("true", "false"), default="true")
    parser.add_argument("--pr", default="", help="one PR number; empty means all")
    parser.add_argument("--actors", default="", help="extra trusted logins")
    parser.add_argument("--summary", type=Path, help="job summary file")
    args = parser.parse_args(argv)

    trusted = frozenset((*TRUSTED_ACTORS, *args.actors.replace(",", " ").split()))
    queue = AutoQueue(args.repo, trusted, dry_run=args.dry_run == "true")
    prs = queue.one(int(args.pr)) if args.pr else queue.sweep()
    rows = [
        f"## Auto-queue ({args.repo}, dry_run={args.dry_run})",
        "",
        "| PR | Author | Decision |",
        "|---|---|---|",
    ]
    failed = False
    for pr in prs:
        decision = queue.handle(pr)
        failed = failed or decision.startswith("error:")
        print(f"PR #{pr.number} ({pr.author}): {decision}", flush=True)
        rows.append(f"| #{pr.number} | {pr.author} | `{decision}` |")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(rows) + "\n")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
