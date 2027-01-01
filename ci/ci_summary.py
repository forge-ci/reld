"""Single required merge gate: fail if any other job in this run attempt did not succeed.

    python -m ci.ci_summary

Runs as the `CI summary` job (`if: always()`) on pull_request and merge_group.
It reads the run attempt's full job list from the API instead of trusting
`needs.*.result`, which reports a reusable-workflow caller as success even when
a job inside it was cancelled. Needs GITHUB_REPOSITORY, GITHUB_RUN_ID,
GITHUB_RUN_ATTEMPT and a GH_TOKEN with actions: read. Mirrors the
obs-rust/obs-studio `CI Gate` and forge-ci/soldr `CI summary` gates.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ci._env import EnvKey  # noqa: E402
from ci._env import require as env_require  # noqa: E402

GATE = "CI summary"
BLOCKING = frozenset(
    {"failure", "cancelled", "timed_out", "startup_failure", "action_required"}
)
# Maintenance jobs, exempted deliberately by exact name. Each one is either
# skipped on pull_request or best-effort housekeeping whose failure says nothing
# about the change:
#   - Cancel superseded queue runs: cancels *other* runs; a 409 race is not a defect.
#   - Cache janitor: needs every job, so it runs after (or alongside) this gate
#     and only evicts caches on merge_group/push.
EXEMPT = frozenset({GATE, "Cancel superseded queue runs", "Cache janitor"})
ATTEMPTS = 5


def blockers(jobs: list[dict]) -> list[tuple[str, str]]:
    """(name, conclusion) of every non-exempt job whose conclusion blocks the gate."""
    return sorted(
        (job["name"], job.get("conclusion") or "")
        for job in jobs
        if job["name"] not in EXEMPT and job.get("conclusion") in BLOCKING
    )


class JobWire(TypedDict):
    """The two fields of a run attempt's job that the gate reads."""

    name: str
    conclusion: str | None


def parse_required_jobs(  # pyrighter: edge
    plan: str, *, skip_lint: str
) -> tuple[str, ...]:
    """Job names the plan says must succeed; an unreadable plan raises (fail closed).

    `Lint` is required unless `ci-mode` verified an attestation for this tree.
    """
    parsed = json.loads(plan)
    names = parsed.get("required_jobs") if isinstance(parsed, dict) else None
    if not isinstance(names, list) or not names:
        raise ValueError("the CI plan names no required job")
    required = tuple(str(name) for name in names)
    return required if skip_lint == "true" else (*required, "Lint")


def parse_jobs(items: list[dict]) -> list[JobWire]:  # pyrighter: edge
    """The API's job objects, narrowed to what `unproven` reads."""
    return [
        JobWire(name=str(item["name"]), conclusion=item.get("conclusion"))
        for item in items
    ]


def unproven(jobs: Sequence[JobWire], required: tuple[str, ...]) -> list[str]:
    """Required names that are missing, skipped or unsuccessful.

    A called run prefixes its job names with the caller job's name.
    """
    missing: list[str] = []
    for name in required:
        found = [
            job
            for job in jobs
            if job["name"] == name or job["name"].endswith(f" / {name}")
        ]
        if not found or any(job["conclusion"] != "success" for job in found):
            missing.append(name)
    return missing


def api(url: str) -> tuple[dict, str]:
    """GET url, retrying transient/rate-limit errors; returns (body, next-page url)."""
    for attempt in range(1, ATTEMPTS + 1):
        request = Request(
            url,
            headers={
                "Authorization": f"Bearer {env_require(EnvKey.GH_TOKEN)}",
                "Accept": "application/vnd.github+json",
            },
        )
        try:
            with urlopen(request, timeout=30) as response:
                link = response.headers.get("Link") or ""
                body = json.loads(response.read())
            nxt = ""
            for part in link.split(","):
                if 'rel="next"' in part:
                    nxt = part.split(";")[0].strip().strip("<>")
            return body, nxt
        except HTTPError as error:
            if error.code not in (403, 429, 500, 502, 503, 504) or attempt == ATTEMPTS:
                raise
            print(
                f"job-list call returned HTTP {error.code}; retry {attempt}/{ATTEMPTS}"
            )
        except URLError as error:
            if attempt == ATTEMPTS:
                raise
            print(f"job-list call failed ({error.reason}); retry {attempt}/{ATTEMPTS}")
        time.sleep(min(60, 5 * 2 ** (attempt - 1)))
    raise AssertionError("unreachable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--skip-lint", default="")
    args = parser.parse_args(argv)
    try:
        required = parse_required_jobs(args.plan, skip_lint=args.skip_lint)
    except ValueError as error:
        print(f"::error::{GATE}: unreadable CI plan: {error}")
        return 1
    repo = env_require(EnvKey.GITHUB_REPOSITORY)
    run_id = env_require(EnvKey.GITHUB_RUN_ID)
    run_attempt = env_require(EnvKey.GITHUB_RUN_ATTEMPT)
    url = (
        f"https://api.github.com/repos/{repo}/actions/runs/{run_id}"
        f"/attempts/{run_attempt}/jobs?per_page=100"
    )
    jobs: list[dict] = []
    while url:
        body, url = api(url)
        jobs += body["jobs"]
    for job in sorted(jobs, key=lambda j: j["name"]):
        print(f"{job.get('conclusion') or job.get('status')!s:>16}  {job['name']}")
    blocked = blockers(jobs)
    if blocked:
        print(f"::error::{GATE}: {len(blocked)} job(s) blocked the gate:")
        for name, conclusion in blocked:
            print(f"::error::  {name}: {conclusion}")
        return 1
    missing = unproven(parse_jobs(jobs), required)
    if missing:
        print(f"::error::{GATE}: planned job(s) did not succeed: {', '.join(missing)}")
        return 1
    print(f"{GATE}: no blocking job among {len(jobs)} in attempt {run_attempt}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
