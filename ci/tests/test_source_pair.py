"""Tests for the scripts behind the comparison and benchmark workflows."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ci import (
    benchmark_setup,
    competition_steps,
    host_platform,
    install_driver_shims,
    run_logged,
    source_pair,
)
from ci.competition_steps import Trigger


def git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    for content in ("old", "new"):
        (path / "file").write_text(content, encoding="utf-8")
        git(path, "add", "file")
        git(path, "commit", "-qm", content)
    monkeypatch.chdir(path)
    return path


def test_export_unpacks_both_commits_without_git(repo: Path, tmp_path: Path) -> None:
    work, evidence = tmp_path / "work", tmp_path / "evidence"
    source_pair.export(git(repo, "rev-parse", "HEAD~1"), work, evidence)
    assert (work / "reld-baseline/file").read_text(encoding="utf-8") == "old"
    assert (work / "reld-candidate/file").read_text(encoding="utf-8") == "new"
    assert not (work / "reld-baseline/.git").exists()
    lines = (evidence / "source-archives.sha256").read_text("utf-8").splitlines()
    for line, side in zip(lines, source_pair.SIDES, strict=True):
        archive = evidence / f"{side}-source.tar"
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert line == f"{digest}  {archive}"


@pytest.mark.parametrize("revision", ["main", "", "abc123", "0" * 40])
def test_only_a_full_known_commit_is_accepted(repo: Path, revision: str) -> None:
    with pytest.raises((source_pair.SourcePairError, subprocess.CalledProcessError)):
        source_pair.resolve_commit(revision)


def fake_builds(
    monkeypatch: pytest.MonkeyPatch, work: Path, versions: dict[str, str]
) -> list[list[str]]:
    """Replace the two Cargo builds with shell scripts that print a version."""
    commands: list[list[str]] = []
    real = subprocess.run

    def run(command: list[str], **kwargs: Any) -> object:
        if command[0] != "cargo":
            return real(command, **kwargs)
        commands.append(command)
        side = "baseline" if "reld-baseline" in command[-1] else "candidate"
        binary = work / f"reld-{side}-target/release/reld"
        binary.parent.mkdir(parents=True)
        binary.write_text(f"#!/bin/sh\necho '{versions[side]}'\n", encoding="utf-8")
        return None

    monkeypatch.setattr(source_pair.subprocess, "run", run)
    return commands


@pytest.mark.skipif(host_platform.is_windows(), reason="runs shell scripts")
def test_build_records_matching_versions_and_checksums(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    version = "reld 1 (non-git-build)"
    same = {"baseline": version, "candidate": version}
    commands = fake_builds(monkeypatch, tmp_path, same)
    source_pair.build(tmp_path, tmp_path, "linkers.sha256")
    assert len(commands) == 2
    for command in commands:
        assert (
            command[:7] == "cargo build --locked --release --package reld --bin".split()
        )
    assert (tmp_path / "baseline-version.txt").read_text("utf-8").strip() == version
    assert len((tmp_path / "linkers.sha256").read_text("utf-8").splitlines()) == 2


@pytest.mark.skipif(host_platform.is_windows(), reason="runs shell scripts")
@pytest.mark.parametrize(
    ("baseline", "candidate", "message"),
    [
        ("1 (non-git-build)", "2 (non-git-build)", "versions differ"),
        ("1 (abc)", "1 (abc)", "not a build without git"),
    ],
)
def test_build_refuses_binaries_that_cannot_be_compared(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    baseline: str,
    candidate: str,
    message: str,
) -> None:
    versions = {"baseline": baseline, "candidate": candidate}
    fake_builds(monkeypatch, tmp_path, versions)
    with pytest.raises(source_pair.SourcePairError, match=message):
        source_pair.build(tmp_path, tmp_path, "linkers.sha256")


def test_competition_baseline(repo: Path) -> None:
    old = git(repo, "rev-parse", "HEAD~1")
    assert competition_steps.baseline(Trigger.DISPATCH, old) == old
    # Nothing in this repository is older than a day.
    with pytest.raises(source_pair.SourcePairError):
        competition_steps.baseline(Trigger.SCHEDULE, old)


def test_nightly_baseline_is_main_as_it_was_a_day_ago(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-01T00:00:00Z")
    (repo / "file").write_text("dated", encoding="utf-8")
    git(repo, "commit", "-qam", "dated")
    dated = git(repo, "rev-parse", "HEAD")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    (repo / "file").write_text("today", encoding="utf-8")
    git(repo, "commit", "-qam", "today")
    assert competition_steps.baseline(Trigger.SCHEDULE, "") == dated


def test_cgroup_needs_both_controllers_and_enables_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[tuple[str, ...], str | None]] = []
    monkeypatch.setattr(
        competition_steps,
        "sudo",
        lambda *command, stdin=None: calls.append((command, stdin)),
    )
    controllers = tmp_path / "cgroup.controllers"
    root = tmp_path / "group"
    controllers.write_text("cpuset memory\n", encoding="utf-8")
    with pytest.raises(source_pair.SourcePairError, match="missing: cpu"):
        competition_steps.cgroup_up(root, tmp_path)
    assert calls == []

    controllers.write_text("cpuset cpu memory\n", encoding="utf-8")
    competition_steps.cgroup_up(root, tmp_path)
    enable = "+memory +cpu\n"
    assert calls == [
        (("tee", str(tmp_path / "cgroup.subtree_control")), enable),
        (("mkdir", "-p", str(root)), None),
        (("tee", str(root / "cgroup.subtree_control")), enable),
    ]


def test_summary_says_when_there_is_no_report(tmp_path: Path) -> None:
    source, destination = tmp_path / "summary.md", tmp_path / "step-summary"
    competition_steps.publish_summary(source, destination)
    assert "did not produce" in destination.read_text(encoding="utf-8")
    source.write_text("results\n", encoding="utf-8")
    competition_steps.publish_summary(source, destination)
    assert destination.read_text(encoding="utf-8").endswith("results\n")


def test_run_logged_keeps_output_and_exit_code(tmp_path: Path) -> None:
    log = tmp_path / "logs/run.log"
    script = "import sys; print('out', flush=True); print('err', file=sys.stderr); sys.exit(3)"
    command = ["--log", str(log), "--", sys.executable, "-c", script]
    assert run_logged.main(command) == 3
    assert run_logged.main(["--append", *command]) == 3
    assert log.read_text(encoding="utf-8").split() == ["out", "err"] * 2


@pytest.mark.parametrize("triple", ["", "aarch64-apple-darwin"])
def test_driver_shims_are_copies_of_reld(tmp_path: Path, triple: str) -> None:
    directory = tmp_path / triple / "release"
    directory.mkdir(parents=True)
    (directory / "reld.exe").write_bytes(b"reld")
    installed = install_driver_shims.install("release", triple, tmp_path, ".exe")
    assert [path.name for path in installed] == ["ld.reld.exe", "ld64.reld.exe"]
    assert all(path.read_bytes() == b"reld" for path in installed)
    with pytest.raises(FileNotFoundError):
        install_driver_shims.install("debug", triple, tmp_path, ".exe")


def test_benchmark_branch_is_replaced_without_history(tmp_path: Path) -> None:
    remote, source = tmp_path / "remote.git", tmp_path / "stats"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    source.mkdir()
    for content in ("1", "2"):
        (source / "latest.json").write_text(content, encoding="utf-8")
        benchmark_setup.publish(source, str(remote), content)
    assert git(remote, "rev-list", "--count", "benchmark-stats") == "1"
    assert git(remote, "show", "benchmark-stats:latest.json") == "2"


def test_benchmark_report_on_other_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_SHA", "abc")
    text = benchmark_setup.report("success", default_branch=False)
    assert "| publish outcome | skipped (not default branch) |" in text
    text = benchmark_setup.report("", default_branch=True)
    assert "| publish outcome | not-run |" in text
    assert "https://github.com/o/r/tree/benchmark-stats |" in text


def test_downloaded_driver_becomes_executable(tmp_path: Path) -> None:
    driver = tmp_path / "ld64.reld"
    with pytest.raises(RuntimeError, match="not downloaded"):
        benchmark_setup.verify_driver(driver)
    driver.write_bytes(b"")
    driver.chmod(0o644)
    benchmark_setup.verify_driver(driver)
    if not host_platform.is_windows():
        assert driver.stat().st_mode & 0o111 == 0o111
