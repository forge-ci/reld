"""Tests for the scripts behind ci.yml's phase 1 jobs. Nothing here builds reld."""

from __future__ import annotations

import io
import sys
import tarfile
from pathlib import Path

import pytest

from ci import (
    host_platform,
    install_nextest,
    phase1_linux,
    phase1_macos,
    phase1_mingw,
    phase1_package,
    phase1_tools,
    windows_ci,
)
from ci._env import EnvKey
from ci.phase1_tools import Phase1Error, Tool


def printer(text: str) -> tuple[str, ...]:
    return (sys.executable, "-c", f"print({text!r})")


def test_versions_are_recorded_before_a_wrong_one_fails(tmp_path: Path) -> None:
    versions = tmp_path / "versions.txt"
    tools = [
        Tool(printer("ld 2.42\nmore"), "2.42"),
        Tool(printer("lld 19\nx"), "18", lines=2),
    ]
    with pytest.raises(Phase1Error, match="is not version 18"):
        phase1_tools.record_versions(tools, versions)
    assert versions.read_text(encoding="utf-8") == "ld 2.42\nlld 19\nx\n"
    phase1_tools.record_versions(tools[:1], versions)


def test_a_failed_test_command_stops_the_log(tmp_path: Path) -> None:
    log = tmp_path / "tests.log"
    failing = (sys.executable, "-c", "print('two'); raise SystemExit(101)")
    with pytest.raises(Phase1Error, match="exit code 101"):
        phase1_tools.log_tests([printer("one"), failing, printer("three")], log)
    assert log.read_text(encoding="utf-8").split() == ["one", "two"]


def test_programs_are_found_on_the_path(tmp_path: Path, monkeypatch) -> None:
    suffix = ".exe" if host_platform.is_windows() else ""
    program = tmp_path / f"ld.lld{suffix}"
    program.write_bytes(b"")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    found, argument = phase1_tools.argv(["ld.lld", "--version"])
    assert Path(found) == program
    assert argument == "--version"
    assert phase1_tools.argv(["missing"]) == ["missing"]


def test_cargo_is_the_configured_front_door(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CARGO_COMMAND", "soldr cargo")
    assert phase1_tools.cargo("test") == ["soldr", "cargo", "test"]
    monkeypatch.delenv("CARGO_COMMAND")
    assert phase1_tools.cargo("test") == ["soldr", "cargo", "test"]


def test_every_lto_fixture_runs_after_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[tuple[list[str], bool]] = []

    def run_logged(command: list[str], log: Path, *, append: bool) -> int:
        runs.append((command, append))
        return int("wrap-lto" in command[-2])

    monkeypatch.setattr(phase1_linux, "run_logged", run_logged)
    assert phase1_linux.lto_tests("aarch64") == ["elf/aarch64/wrap-lto/clang"]
    assert [append for _, append in runs] == [False, True, True, True]
    assert all(command[-1] == "--exact" for command, _ in runs)


@pytest.mark.parametrize(
    ("module", "arguments", "last"),
    [
        (phase1_linux, (), ["-p", "reld", "--test", "integration"]),
        (
            phase1_mingw,
            ("x86_64-pc-windows-gnu",),
            ["--test", "acceptance", "--", "--list"],
        ),
    ],
)
def test_native_tests_build_first_and_share_one_log(
    monkeypatch: pytest.MonkeyPatch, module, arguments: tuple[str, ...], last: list[str]
) -> None:
    steps: list[str] = []
    logged: list[list[str]] = []
    monkeypatch.setattr(module, "run", lambda command: steps.append(command[2]))
    monkeypatch.setattr(module, "log_tests", logged.extend)
    monkeypatch.setattr(
        phase1_linux.install_driver_shims, "main", lambda argv: steps.append(argv[0])
    )
    module.native_tests(*arguments)
    assert steps[0] == "build"
    assert logged[-1][-4:] == last
    for command in logged:
        assert command[:3] == ["soldr", "cargo", "test"]
        assert all(argument in command for argument in arguments)


def test_macos_replays_the_archive_with_the_shared_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged: list[list[str]] = []
    monkeypatch.setenv("PHASE1_NEXTEST_ARCHIVE", "/w/tests.tar.zst")
    monkeypatch.setenv("GITHUB_WORKSPACE", "/w")
    monkeypatch.setattr(phase1_macos, "log_tests", logged.extend)
    phase1_macos.native_tests()
    run, listing = logged
    assert run[:4] == ["soldr", "cargo", "nextest", "run"]
    assert run[-1] == windows_ci.PHASE1_NATIVE_FILTER
    assert listing[3] == "list"
    assert listing[-1] == windows_ci.PHASE1_ACCEPTANCE_LIST_FILTER
    for command in logged:
        assert "--workspace-remap" in command and "/w/tests.tar.zst" in command


def test_macos_links_with_the_staged_reld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reld = tmp_path / "reld"
    monkeypatch.setattr(phase1_macos, "RELD", reld)
    with pytest.raises(Phase1Error, match="is missing"):
        phase1_macos.linker_environment()
    reld.write_bytes(b"")
    assert phase1_macos.linker_environment() == {
        EnvKey.CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER: str(reld),
        EnvKey.CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS: "-Clinker-flavor=ld64.lld",
    }


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty working directory, with run ids and a stand-in transfer script."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    script = tmp_path / "transfer.py"
    script.write_text(
        "import pathlib, sys\n"
        "pathlib.Path('arguments').write_text(' '.join(sys.argv[1:]))\n"
        "sys.exit(pathlib.Path('down').exists())\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(phase1_package, "TRANSFER", str(script))
    return tmp_path


def test_handoff_names_the_attempt_that_made_the_package(package: Path) -> None:
    command = ["handoff", "--name", "tests-mac", "--github-output", "out", "reld"]
    assert phase1_package.main(command) == 0
    outputs = (package / "out").read_text(encoding="utf-8").splitlines()
    assert outputs == ["tests-mac=2", "uploaded=true"]
    arguments = (package / "arguments").read_text(encoding="utf-8")
    assert "--key reld/7/2/tests-mac.tar" in arguments
    assert "--oidc --compress auto --ttl-secs 21600" in arguments
    assert arguments.endswith("--path phase1-tests.tar.zst --path reld")


def test_fetch_uses_the_producers_attempt(package: Path) -> None:
    command = ["fetch", "--name", "tests-mac", "--attempt", "1", "--github-output"]
    assert phase1_package.main([*command, "out"]) == 0
    assert (package / "out").read_text(encoding="utf-8") == "fetched=true\n"
    arguments = (package / "arguments").read_text(encoding="utf-8")
    assert arguments.endswith("--key reld/7/1/tests-mac.tar")
    for option in ("--oidc", "--extract", "--dest phase1-package", "--wait-secs 30"):
        assert option in arguments


def test_an_unavailable_cache_falls_back_to_the_github_artifact(package: Path) -> None:
    (package / "down").touch()
    assert phase1_package.handoff("tests-mac", ["reld"]) == ["uploaded=false"]
    assert phase1_package.fetch("tests-mac", "1") == ["fetched=false"]


def test_stage_makes_the_binaries_executable(package: Path) -> None:
    (package / "phase1-package").mkdir()
    (package / "phase1-package/reld").write_bytes(b"reld")
    phase1_package.stage(["reld"])
    staged = package / "target/debug/reld"
    assert staged.read_bytes() == b"reld"
    if not host_platform.is_windows():
        assert staged.stat().st_mode & 0o111 == 0o111


@pytest.mark.parametrize("name", ["cargo-nextest", "cargo-nextest.exe"])
def test_nextest_is_unpacked_from_its_archive(tmp_path: Path, name: str) -> None:
    archive = tmp_path / "nextest.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        for member, data in (("README", b"no"), (f"./{name}", b"yes")):
            info = tarfile.TarInfo(member)
            info.size = len(data)
            handle.addfile(info, io.BytesIO(data))
    installed = install_nextest.extract(archive, tmp_path / "bin")
    assert installed == tmp_path / "bin" / name
    assert installed.read_bytes() == b"yes"


def test_an_archive_without_nextest_is_refused(tmp_path: Path) -> None:
    archive = tmp_path / "empty.tar.gz"
    with tarfile.open(archive, "w:gz"):
        pass
    with pytest.raises(RuntimeError, match="contains no cargo-nextest"):
        install_nextest.extract(archive, tmp_path / "bin")
