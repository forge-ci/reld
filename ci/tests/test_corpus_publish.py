"""Tests for `ci/corpus_publish.py` against a local bare repository."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ci import corpus_publish


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    path = tmp_path / "remote.git"
    git("init", "--bare", "-q", str(path))
    return path


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "corpus-output"
    path.mkdir()
    (path / "report.json").write_text("1", encoding="utf-8")
    return path


def files(remote: Path) -> list[str]:
    return git(
        "-C", str(remote), "ls-tree", "-r", "--name-only", "benchmark-stats"
    ).split()


def commits(remote: Path) -> str:
    return git("-C", str(remote), "rev-list", "--count", "benchmark-stats")


def test_creates_the_branch_and_keeps_other_files(
    remote: Path, source: Path, tmp_path: Path
) -> None:
    corpus_publish.publish(source, str(remote), "abc")
    assert files(remote) == ["corpus/report.json"]

    # Another publisher adds its own file; an old corpus file must disappear.
    other = tmp_path / "other"
    git("clone", "-q", "-b", "benchmark-stats", str(remote), str(other))
    (other / "chart.svg").write_text("x", encoding="utf-8")
    (other / "corpus" / "old.json").write_text("x", encoding="utf-8")
    git("-C", str(other), "add", "-A")
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    git("-C", str(other), *identity, "commit", "-qm", "other")
    git("-C", str(other), "push", "-q")

    (source / "report.json").write_text("2", encoding="utf-8")
    corpus_publish.publish(source, str(remote), "def")
    assert files(remote) == ["chart.svg", "corpus/report.json"]
    assert commits(remote) == "3"


def test_unchanged_corpus_is_not_committed(remote: Path, source: Path) -> None:
    corpus_publish.publish(source, str(remote), "abc")
    corpus_publish.publish(source, str(remote), "def")
    assert commits(remote) == "1"


def test_rejected_push_is_tried_three_times(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(corpus_publish, "publish_once", lambda *_args: False)
    with pytest.raises(RuntimeError, match="rejected 3 times"):
        corpus_publish.publish(source, "unused", "abc", pauses.append)
    assert len(pauses) == 2


def test_unreadable_remote_is_an_error(source: Path, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="ls-remote"):
        corpus_publish.publish(source, str(tmp_path / "missing"), "abc")


def test_report_names_the_outcome() -> None:
    now = datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    text = corpus_publish.report("abc", "o/r", "", now)
    assert "| generated timestamp | 2027-01-02T03:04:05Z |" in text
    assert "| publish outcome | not-run |" in text
