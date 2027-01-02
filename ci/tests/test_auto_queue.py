"""Tests for `.github/scripts/auto_queue.py`."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/auto_queue.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("auto_queue", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


aq = load()
TRUSTED = frozenset(aq.TRUSTED_ACTORS)


def node(**changes: Any) -> dict[str, Any]:
    check = changes.pop("check", {"name": "CI summary", "conclusion": "SUCCESS"})
    labels = changes.pop("labels", [])
    contexts = {"contexts": {"nodes": [check]}} if check else None
    return {
        "id": "PR_1",
        "number": 7,
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "isInMergeQueue": False,
        "autoMergeRequest": None,
        "author": {"login": "zackees"},
        "labels": {"nodes": [{"name": name} for name in labels]},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": contexts}}]},
        **changes,
    }


@pytest.mark.parametrize(
    ("changes", "decision"),
    [
        ({}, "eligible"),
        ({"check": None}, "eligible"),
        ({"check": {"name": "CI summary", "status": "IN_PROGRESS"}}, "eligible"),
        ({"check": {"name": "Other", "conclusion": "FAILURE"}}, "eligible"),
        (
            {"check": {"name": "CI summary", "conclusion": "FAILURE"}},
            "skip:ci-summary-failure",
        ),
        (
            {"check": {"context": "CI summary", "state": "ERROR"}},
            "skip:ci-summary-error",
        ),
        ({"state": "MERGED"}, "skip:state-merged"),
        ({"isInMergeQueue": True}, "queued-already"),
        (
            {"autoMergeRequest": {"mergeMethod": "MERGE"}},
            "queued-already:auto-merge-merge",
        ),
        ({"baseRefName": "stack"}, "skip:base-stack"),
        ({"isDraft": True}, "skip:draft"),
        ({"author": {"login": "someone"}}, "skip:untrusted-author-someone"),
        ({"author": None}, "skip:untrusted-author-ghost"),
        ({"labels": ["Hold", "bug", "wip"]}, "skip:label-hold,wip"),
        ({"mergeable": "CONFLICTING"}, "skip:mergeable-conflicting"),
    ],
)
def test_decision(changes: dict[str, Any], decision: str) -> None:
    assert aq.decide(aq.parse_pr(node(**changes)), TRUSTED) == decision


class FakeGh:
    """Answers `gh` calls in order and records them."""

    def __init__(self, *answers: tuple[bool, str]) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> Any:
        self.calls.append(list(args))
        return aq.GhResult(*self.answers.pop(0))


def queue(gh: FakeGh, *, dry_run: bool = False) -> Any:
    return aq.AutoQueue(
        "o/r", TRUSTED, dry_run=dry_run, gh=gh, pause=lambda _seconds: None
    )


@pytest.mark.parametrize(
    ("answers", "decision"),
    [
        ([(True, "{}")], "enqueued"),
        ([(False, "Pull request is already in the queue")], "enqueued"),
        ([(False, "check is expected"), (True, "")], "enqueued"),
        ([(False, "no"), (False, "the merge queue owns it")], "enqueued"),
        ([(False, "no"), (False, "HTTP 502")], "error:enqueue-failed"),
    ],
)
def test_enqueue(answers: list[tuple[bool, str]], decision: str) -> None:
    gh = FakeGh(*answers)
    assert queue(gh).handle(aq.parse_pr(node())) == decision
    assert not gh.answers
    if len(answers) == 2:
        assert gh.calls[1] == "pr merge 7 --repo o/r --auto --merge".split()


def test_dry_run_changes_nothing() -> None:
    gh = FakeGh()
    assert queue(gh, dry_run=True).handle(aq.parse_pr(node())) == "would-enqueue"
    assert gh.calls == []


def test_unknown_mergeability_is_read_again_once() -> None:
    gh = FakeGh((True, json.dumps(node(mergeable="CONFLICTING"))))
    unknown = aq.parse_pr(node(mergeable="UNKNOWN"))
    assert queue(gh).handle(unknown) == "skip:mergeable-conflicting"


def test_failed_read_is_an_error() -> None:
    with pytest.raises(RuntimeError, match="bad credentials"):
        queue(FakeGh((False, "bad credentials"))).sweep()
