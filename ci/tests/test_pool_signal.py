"""Tests for `ci/pool_signal.py`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ci import pool_signal
from ci.pool_signal import Run

LABELS = '["self-hosted", "Pool"]'
PUSH = Run("push", "Org/repo", "")


def status(*hosts: dict[str, Any], **entry: Any) -> dict[str, Any]:
    return {
        "schema": "forge-ci.pool-status",
        "version": 1,
        "orgs": {"org": {"state": "ok", "dispatcher": {"hosts": list(hosts)}, **entry}},
    }


def lane(**changes: Any) -> dict[str, Any]:
    return {"labels": ["self-hosted", "pool", "x64"], "age_s": 5, **changes}


@pytest.mark.parametrize(
    ("document", "unavailable"),
    [
        (status(lane()), False),
        (status(lane(hold={"reason": "busy"})), False),
        (status(lane(hold={"reason": "drain"})), True),
        (status(lane(age_s=181)), True),
        (status(lane(labels=["other"])), True),
        (status(), True),
        (status(dispatcher=None), True),
        (status(lane(age_s=None)), None),
        (status(lane(labels=None)), None),
        (status(lane(age_s=True), lane()), False),
        (status(state="stale"), None),
        ({"schema": "other", "version": 1}, None),
        ([], None),
    ],
)
def test_pool_status(document: object, unavailable: bool | None) -> None:
    text = json.dumps(document)
    assert pool_signal.decide(PUSH, LABELS, "", lambda _org: text) is unavailable


@pytest.mark.parametrize(
    ("run", "labels", "mode"),
    [
        (PUSH, "", ""),
        (PUSH, LABELS, "hosted"),
        (Run("pull_request_target", "o/r", "o/r"), LABELS, ""),
        (Run("pull_request", "o/r", "fork/r"), LABELS, ""),
        (Run("workflow_run", "o/r", "fork/r"), LABELS, ""),
    ],
)
def test_ineligible_run_does_not_read_the_status(
    run: Run, labels: str, mode: str
) -> None:
    def fail(_org: str) -> str:
        raise AssertionError("must not be read")

    assert pool_signal.decide(run, labels, mode, fail) is False


def test_same_repository_pull_request_is_eligible() -> None:
    run = Run("pull_request", "org/r", "org/r")
    assert (
        pool_signal.decide(run, LABELS, "", lambda _org: json.dumps(status())) is True
    )


def test_network_error_keeps_jobs_on_the_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise OSError("offline")

    monkeypatch.setattr(pool_signal, "urlopen", fail)
    output = tmp_path / "output"
    arguments = ["--labels", LABELS, "--event", "push", "--repo", "org/r"]
    assert pool_signal.main([*arguments, "--github-output", str(output)]) == 0
    assert output.read_text(encoding="utf-8") == "pool-unavailable=false\n"


def test_malformed_labels_are_reported_as_unknown() -> None:
    assert pool_signal.decide(PUSH, "{}", "", lambda _org: json.dumps(status())) is None
