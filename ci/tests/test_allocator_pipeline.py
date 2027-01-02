"""Tests for `ci/allocator_pipeline.py`. Nothing here builds reld."""

from __future__ import annotations

import hashlib
import subprocess
from contextlib import ExitStack
from pathlib import Path

import pytest

from ci import allocator_pipeline as pipeline
from ci import allocator_source_cleanup
from ci.allocator_pipeline import PipelineError, Source, Toolchain


@pytest.fixture
def source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Source:
    """A one-commit repository described the way the pinned sources are."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        command = ["git", "-C", str(repo), *identity, *args]
        return subprocess.run(
            command, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    (repo / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    git("add", "Cargo.toml")
    git("commit", "-qm", "one")
    revision = git("rev-parse", "HEAD")
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", revision],
        check=True,
        capture_output=True,
    ).stdout
    monkeypatch.setattr(pipeline, "REPO_ROOT", repo)
    tree = git("rev-parse", "HEAD^{tree}")
    return Source(
        "source-e0868677", revision, tree, hashlib.sha256(archive).hexdigest()
    )


def toolchain(tmp_path: Path) -> Toolchain:
    return Toolchain(Path("/cargo"), Path("/rustup"), tmp_path, tmp_path / "home")


def test_archive_is_written_once_and_checked(source: Source, tmp_path: Path) -> None:
    path = tmp_path / "source.tar"
    source.write_archive(path)
    source.write_archive(path)
    path.write_bytes(b"changed")
    with pytest.raises(PipelineError, match="checksum"):
        source.write_archive(path)


def test_archive_refuses_another_tree(source: Source, tmp_path: Path) -> None:
    other = Source(source.name, source.revision, "0" * 40, source.archive_sha256)
    with pytest.raises(PipelineError, match="unexpected tree"):
        other.write_archive(tmp_path / "source.tar")


def test_unpacked_source_is_removed_again(
    source: Source, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "source.tar"
    source.write_archive(archive)
    state = tmp_path / "repo/target/allocator-profiles"
    root = tmp_path / "repo"
    monkeypatch.setattr(
        pipeline, "cleanup", lambda paths: allocator_source_cleanup.cleanup(paths, root)
    )
    with pytest.raises(ZeroDivisionError), ExitStack() as cleanups:
        unpacked = pipeline.unpack(archive, source.name, state, cleanups)
        assert (unpacked / "Cargo.toml").is_file()
        raise ZeroDivisionError
    assert list(state.iterdir()) == []


def test_build_environment_inherits_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUSTFLAGS", "-Cfoo")
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        pipeline.subprocess,
        "run",
        lambda command, **options: calls.append((list(command), options["env"])),
    )
    built = toolchain(tmp_path).build(
        tmp_path / "source", tmp_path / "out", pipeline.FEATURES
    )
    assert built == tmp_path / "out/release/reld"
    command, environment = calls[0]
    assert "--no-default-features --features fork,plugins,zstd" in " ".join(command)
    assert "--locked" in command
    assert "RUSTFLAGS" not in environment
    assert environment["PATH"] == "/cargo:/usr/bin:/bin"
    assert environment["CARGO_TARGET_DIR"] == str(tmp_path / "out")


@pytest.mark.parametrize("name", ["RUSTFLAGS", "MIMALLOC_PROF"])
def test_contaminated_environment_is_refused(name: str) -> None:
    names = [*pipeline.PROFILER_ENV_VARS, *pipeline.BUILD_ENV_VARS]
    with pytest.raises(PipelineError, match=name):
        pipeline.reject_contamination({name: "1", "PATH": "/bin"}, names)
    pipeline.reject_contamination({"PATH": "/bin"}, names)


@pytest.mark.parametrize(
    "line", ['mimalloc-pprof feature "pprof"', "mimalloc-pprof/dhat"]
)
def test_profiling_features_are_recognized(line: str) -> None:
    assert pipeline.PROFILING_FEATURE.search(f"├── {line}")
    assert not pipeline.PROFILING_FEATURE.search('mimalloc-pprof feature "default"')


def test_source_names_match_the_cleanup_rules() -> None:
    patterns = allocator_source_cleanup.SOURCE_PATTERNS
    benchmark = patterns[Path("target/allocator-benchmark")]
    assert benchmark.fullmatch(f"baseline-{pipeline.BASELINE.name}.abcd1234")
    assert benchmark.fullmatch(f"candidate-{pipeline.CANDIDATE.name}.abcd1234")
    profiles = patterns[Path("target/allocator-profiles")]
    assert profiles.fullmatch(f"{pipeline.CANDIDATE.name}.abcd1234")
