"""Expensive lanes must not run on pull_request; the PR/merge queue is Linux-only (CI summary)."""

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).parents[2] / ".github" / "workflows"


def triggers(name: str) -> str:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return re.search(r"^on:\n((?:[ #].*\n|\n)*)", text, re.M).group(1)


# These build the product, so they run nightly and never on a pull request or in
# the merge queue (GEN-047).
NIGHTLY = (
    "allocator-benchmark.yml",
    "cross-ship.yml",
    "linux-linker-competition.yml",
    "sanitizers.yml",
    "release.yml",
    "scale-gate-linux.yml",
    "selfhost-linux.yml",
)


@pytest.mark.parametrize("name", NIGHTLY)
def test_product_build_lane_is_nightly_and_off_pull_request(name: str) -> None:
    block = triggers(name)
    top = re.findall(r"^  ([a-z_]+):", block, re.M)
    assert "pull_request" not in top
    assert "merge_group" not in top
    assert "workflow_dispatch" in top
    assert "schedule" in top
    assert re.search(r'cron: "\d+ \d+ \* \* \*"', block), "not nightly"


# Owner decision 2026-12-31: macOS and Windows runners are used nightly and for
# release only, never on a pull request, the merge queue or an ordinary push.
NATIVE_ONLY_NIGHTLY = ("linker-artifacts.yml", "linker-modes.yml", "stress.yml")


@pytest.mark.parametrize("name", NATIVE_ONLY_NIGHTLY)
def test_workflow_with_native_legs_runs_nightly_not_on_push(name: str) -> None:
    block = triggers(name)
    top = re.findall(r"^  ([a-z_]+):", block, re.M)
    assert not {"push", "pull_request", "merge_group"} & set(top)
    assert "workflow_dispatch" in top
    assert re.search(r'cron: "\d+ \d+ \* \* \*"', block), "not nightly"


@pytest.mark.parametrize(
    "name", ("cross-ship.yml", "linux-linker-competition.yml", "sanitizers.yml")
)
def test_former_push_lane_does_not_build_on_push(name: str) -> None:
    assert "push" not in re.findall(r"^  ([a-z_]+):", triggers(name), re.M)
